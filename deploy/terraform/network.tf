# Own VPC (nothing shared with other projects in the account) over 2 AZs: public subnets (load balancer, and with
# nat_mode = none the Fargate tasks and the GPU host), private subnets (RDS, the registrar Lambda, and with a NAT the
# tasks and the GPU host). S3 traffic never leaves AWS's network (gateway endpoint, free).
# Inbound from the internet reaches only the load balancer, and only from allowed_cidrs.

data "aws_availability_zones" "available" { state = "available" }
data "aws_caller_identity" "me" {}

locals {
  name    = "${var.project}-${var.environment}"
  tags    = { Project = var.project, Environment = var.environment, ManagedBy = "terraform" }
  azs     = slice(data.aws_availability_zones.available.names, 0, 2)
  account = data.aws_caller_identity.me.account_id
  nat     = var.nat_mode != "none"
  # where the Fargate tasks and the GPU host run, and whether they need a public IP for their outbound calls
  app_subnets = local.nat ? aws_subnet.private[*].id : aws_subnet.public[*].id
  public_ip   = !local.nat
}

resource "aws_vpc" "this" {
  cidr_block           = var.vpc_cidr
  enable_dns_hostnames = true
  enable_dns_support   = true
  tags                 = { Name = local.name }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = local.name }
}

resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.this.id
  cidr_block              = cidrsubnet(aws_vpc.this.cidr_block, 8, count.index)
  availability_zone       = local.azs[count.index]
  map_public_ip_on_launch = false # only what asks for one (tasks with assign_public_ip, the GPU host) gets one
  tags                    = { Name = "${local.name}-public-${count.index}" }
}

resource "aws_subnet" "private" {
  count             = 2
  vpc_id            = aws_vpc.this.id
  cidr_block        = cidrsubnet(aws_vpc.this.cidr_block, 8, 10 + count.index)
  availability_zone = local.azs[count.index]
  tags              = { Name = "${local.name}-private-${count.index}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }
  tags = { Name = "${local.name}-public" }
}

resource "aws_route_table_association" "public" {
  count          = 2
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = "${local.name}-private" }
}

resource "aws_route_table_association" "private" {
  count          = 2
  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

# S3 without the internet (model downloads, the audit archive, ECR image layers): free gateway endpoint
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.this.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.public.id, aws_route_table.private.id]
  tags              = { Name = "${local.name}-s3" }
}

# Without a NAT the registrar Lambda (private subnet) still needs SNS: one interface endpoint in one AZ (~USD 7/month)
resource "aws_vpc_endpoint" "sns" {
  count               = local.nat ? 0 : 1
  vpc_id              = aws_vpc.this.id
  service_name        = "com.amazonaws.${var.region}.sns"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = [aws_subnet.private[0].id]
  security_group_ids  = [aws_security_group.endpoints.id]
  private_dns_enabled = true
  tags                = { Name = "${local.name}-sns" }
}

# ---------------------------------------------------------------- NAT (optional)
resource "aws_eip" "nat" {
  count  = local.nat ? 1 : 0
  domain = "vpc"
  tags   = { Name = "${local.name}-nat" }
}

resource "aws_nat_gateway" "this" {
  count         = var.nat_mode == "gateway" ? 1 : 0
  allocation_id = aws_eip.nat[0].id
  subnet_id     = aws_subnet.public[0].id
  tags          = { Name = local.name }
  depends_on    = [aws_internet_gateway.this]
}

data "aws_ssm_parameter" "nat_ami" {
  count = var.nat_mode == "instance" ? 1 : 0
  name  = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_instance" "nat" {
  count                       = var.nat_mode == "instance" ? 1 : 0
  ami                         = data.aws_ssm_parameter.nat_ami[0].value
  instance_type               = "t4g.nano"
  subnet_id                   = aws_subnet.public[0].id
  vpc_security_group_ids      = [aws_security_group.nat[0].id]
  source_dest_check           = false
  associate_public_ip_address = true
  metadata_options {
    http_tokens = "required"
  }
  user_data = <<-EOT
    #!/bin/bash
    set -e
    dnf install -y iptables-services
    echo 'net.ipv4.ip_forward = 1' > /etc/sysctl.d/90-nat.conf && sysctl -p /etc/sysctl.d/90-nat.conf
    IF=$(ip route show default | awk '{print $5}' | head -1)
    iptables -t nat -A POSTROUTING -o "$IF" -s ${var.vpc_cidr} -j MASQUERADE
    iptables -F FORWARD
    service iptables save && systemctl enable --now iptables
  EOT
  tags      = { Name = "${local.name}-nat" }
}

resource "aws_eip_association" "nat" {
  count         = var.nat_mode == "instance" ? 1 : 0
  instance_id   = aws_instance.nat[0].id
  allocation_id = aws_eip.nat[0].id
}

resource "aws_route" "private_nat" {
  count                  = local.nat ? 1 : 0
  route_table_id         = aws_route_table.private.id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = var.nat_mode == "gateway" ? aws_nat_gateway.this[0].id : null
  network_interface_id   = var.nat_mode == "instance" ? aws_instance.nat[0].primary_network_interface_id : null
}

# ---------------------------------------------------------------- security groups
resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "admin console, MLflow and stream API: HTTPS from allowed_cidrs"
  vpc_id      = aws_vpc.this.id
  dynamic "ingress" {
    for_each = [80, 443] # 80 only redirects to 443
    content {
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      cidr_blocks = var.allowed_cidrs
    }
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [var.vpc_cidr]
  }
}

# one group per role; rules between groups are added below (no cycles inside the group blocks)
resource "aws_security_group" "stream" {
  name        = "${local.name}-stream"
  description = "stream task"
  vpc_id      = aws_vpc.this.id
}

resource "aws_security_group" "console" {
  name        = "${local.name}-console"
  description = "admin console task (frontend + platform)"
  vpc_id      = aws_vpc.this.id
}

resource "aws_security_group" "mlflow" {
  name        = "${local.name}-mlflow"
  description = "MLflow tracking server / registry"
  vpc_id      = aws_vpc.this.id
}

resource "aws_security_group" "gpu" {
  name        = "${local.name}-gpu"
  description = "GPU serving host: Fraud Model API from the stream and the console only"
  vpc_id      = aws_vpc.this.id
}

resource "aws_security_group" "rds" {
  name        = "${local.name}-rds"
  description = "MLflow database: from MLflow only"
  vpc_id      = aws_vpc.this.id
}

resource "aws_security_group" "lambda" {
  name        = "${local.name}-lambda"
  description = "registrar Lambda (reaches MLflow, S3 and SNS)"
  vpc_id      = aws_vpc.this.id
}

resource "aws_security_group" "endpoints" {
  name        = "${local.name}-endpoints"
  description = "interface VPC endpoints: HTTPS from inside the VPC"
  vpc_id      = aws_vpc.this.id
  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }
}

resource "aws_security_group" "nat" {
  count       = var.nat_mode == "instance" ? 1 : 0
  name        = "${local.name}-nat"
  description = "NAT instance: anything from inside the VPC out to the internet"
  vpc_id      = aws_vpc.this.id
  ingress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [var.vpc_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

locals {
  # (group, port, source group) inbound rules: who may talk to whom
  ingress_rules = {
    alb-console   = { sg = aws_security_group.console.id, port = 80, from = aws_security_group.alb.id }
    alb-stream    = { sg = aws_security_group.stream.id, port = 8003, from = aws_security_group.alb.id }
    alb-mlflow    = { sg = aws_security_group.mlflow.id, port = 5000, from = aws_security_group.alb.id }
    console-strm  = { sg = aws_security_group.stream.id, port = 8003, from = aws_security_group.console.id }
    console-mlf   = { sg = aws_security_group.mlflow.id, port = 5000, from = aws_security_group.console.id }
    lambda-mlflow = { sg = aws_security_group.mlflow.id, port = 5000, from = aws_security_group.lambda.id }
    stream-gpu    = { sg = aws_security_group.gpu.id, port = 8080, from = aws_security_group.stream.id }
    console-gpu   = { sg = aws_security_group.gpu.id, port = 8080, from = aws_security_group.console.id }
    console-expl  = { sg = aws_security_group.gpu.id, port = 8000, from = aws_security_group.console.id }
    mlflow-rds    = { sg = aws_security_group.rds.id, port = 5432, from = aws_security_group.mlflow.id }
  }
  egress_all = {
    stream = aws_security_group.stream.id, console = aws_security_group.console.id, mlflow = aws_security_group.mlflow.id
    gpu    = aws_security_group.gpu.id, lambda = aws_security_group.lambda.id
  }
}

resource "aws_vpc_security_group_ingress_rule" "this" {
  for_each                     = local.ingress_rules
  security_group_id            = each.value.sg
  referenced_security_group_id = each.value.from
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
  description                  = each.key
}

resource "aws_vpc_security_group_egress_rule" "this" {
  for_each          = local.egress_all
  security_group_id = each.value
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
  description       = "outbound (AWS APIs, ECR, Hugging Face for the GPU host)"
}
