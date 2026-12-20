# The network: an own VPC (nothing shared with other projects in the account) over 2 AZs.
#   public subnets   the load balancer; with nat_mode = none also the Fargate tasks and the GPU host (public IP for
#                    their outbound calls only: their security groups accept nothing from the internet)
#   private subnets  RDS and the VPC Lambdas; with a NAT also the tasks and the GPU host
# S3 traffic never leaves AWS's network (gateway endpoint, free). Inbound from the internet reaches only the load
# balancer, and only from allowed_cidrs. One security group per role; the rules at the end say who may talk to whom.

data "aws_availability_zones" "available" {
  #checkov:skip=CKV_AWS_394:the first two available zones of the region; the subnets are created once and never move
  state = "available"
  filter { # the region's own zones, never an opted-in Local Zone (it would sort first: ap-south-1-ccu-1a)
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, 2)
  nat = var.nat_mode != "none"
}

resource "aws_vpc" "this" {
  cidr_block           = var.vpc_cidr
  enable_dns_hostnames = true
  enable_dns_support   = true
  tags                 = { Name = var.name }
}

# NFR-08: the VPC's traffic metadata is kept for investigations (rejected connections included)
resource "aws_flow_log" "this" {
  vpc_id               = aws_vpc.this.id
  traffic_type         = "ALL"
  log_destination_type = "cloud-watch-logs"
  log_destination      = aws_cloudwatch_log_group.flow.arn
  iam_role_arn         = aws_iam_role.flow.arn
}

resource "aws_cloudwatch_log_group" "flow" {
  #checkov:skip=CKV_AWS_338:retention is log_retention_days per environment (cost); audit records live in S3 for 5 years
  name              = "/vpc/${var.name}/flow"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}

resource "aws_iam_role" "flow" {
  name = "${var.name}-vpc-flow"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "vpc-flow-logs.amazonaws.com" }
  }] })
}

resource "aws_iam_role_policy" "flow" {
  name = "${var.name}-vpc-flow"
  role = aws_iam_role.flow.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Resource = "${aws_cloudwatch_log_group.flow.arn}:*",
    Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
  }] })
}

# the default security group of the VPC: no rules (everything uses its own group below)
resource "aws_default_security_group" "this" {
  vpc_id = aws_vpc.this.id
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = var.name }
}

resource "aws_subnet" "public" {
  count                   = 2
  vpc_id                  = aws_vpc.this.id
  cidr_block              = cidrsubnet(aws_vpc.this.cidr_block, 8, count.index)
  availability_zone       = local.azs[count.index]
  map_public_ip_on_launch = false # only what asks for one (tasks with assign_public_ip, the GPU host) gets one
  tags                    = { Name = "${var.name}-public-${count.index}" }
}

resource "aws_subnet" "private" {
  count             = 2
  vpc_id            = aws_vpc.this.id
  cidr_block        = cidrsubnet(aws_vpc.this.cidr_block, 8, 10 + count.index)
  availability_zone = local.azs[count.index]
  tags              = { Name = "${var.name}-private-${count.index}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }
  tags = { Name = "${var.name}-public" }
}

resource "aws_route_table_association" "public" {
  count          = 2
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = "${var.name}-private" }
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
  tags              = { Name = "${var.name}-s3" }
}

# Without a NAT the registrar Lambda (private subnet) still needs SNS: one interface endpoint in one AZ (~USD 7/month)
resource "aws_vpc_endpoint" "sns" {
  count               = local.nat ? 0 : 1
  vpc_id              = aws_vpc.this.id
  service_name        = "com.amazonaws.${var.region}.sns"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = [aws_subnet.private[0].id]
  security_group_ids  = [aws_security_group.this["endpoints"].id]
  private_dns_enabled = true
  tags                = { Name = "${var.name}-sns" }
}

# ---------------------------------------------------------------- NAT (optional: nat_mode)
resource "aws_eip" "nat" {
  count  = local.nat ? 1 : 0
  domain = "vpc"
  tags   = { Name = "${var.name}-nat" }
}

resource "aws_nat_gateway" "this" {
  count         = var.nat_mode == "gateway" ? 1 : 0
  allocation_id = aws_eip.nat[0].id
  subnet_id     = aws_subnet.public[0].id
  tags          = { Name = var.name }
  depends_on    = [aws_internet_gateway.this]
}

data "aws_ssm_parameter" "nat_ami" {
  count = var.nat_mode == "instance" ? 1 : 0
  name  = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_instance" "nat" {
  #checkov:skip=CKV2_AWS_41:the NAT instance only forwards packets: it calls no AWS API, so it has no role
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
  root_block_device {
    encrypted = true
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
  tags      = { Name = "${var.name}-nat" }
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

# ---------------------------------------------------------------- security groups: one per role
resource "aws_security_group" "alb" {
  #checkov:skip=CKV2_AWS_5:attached to the load balancer in the edge module
  name        = "${var.name}-alb"
  description = "admin console, MLflow and stream API: HTTPS from allowed_cidrs"
  vpc_id      = aws_vpc.this.id
  dynamic "ingress" {
    for_each = [80, 443] # 80 only redirects to 443
    content {
      description = ingress.value == 80 ? "HTTP, redirected to HTTPS" : "HTTPS"
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      cidr_blocks = var.allowed_cidrs
    }
  }
  egress {
    description = "to the services inside the VPC"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [var.vpc_cidr]
  }
  egress {
    # the Cognito login (authenticate-cognito): the load balancer itself calls the user pool's token and userinfo
    # endpoints (<domain>.auth.<region>.amazoncognito.com), which are on the internet; without it sign-in ends in a 500
    description = "HTTPS to the Cognito login endpoints"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

locals {
  # role => description; their rules are below (no rules inside the group blocks: no cycles between groups)
  roles = {
    stream    = "stream task"
    console   = "admin console task (frontend + platform)"
    mlflow    = "MLflow tracking server / registry"
    gpu       = "GPU serving host: Fraud Model API from the stream and the console only"
    rds       = "PostgreSQL (MLflow, the dataset): from MLflow and the dataset Lambda only"
    dataset   = "dataset Lambda (reaches the database and S3)"
    lambda    = "registrar Lambda (reaches MLflow, S3 and SNS)"
    endpoints = "interface VPC endpoints: HTTPS from inside the VPC"
  }
}

resource "aws_security_group" "this" {
  #checkov:skip=CKV2_AWS_5:every group is attached by the module that runs the role (Checkov does not follow for_each)
  for_each    = local.roles
  name        = "${var.name}-${each.key}"
  description = each.value
  vpc_id      = aws_vpc.this.id
}

resource "aws_security_group" "nat" {
  count       = var.nat_mode == "instance" ? 1 : 0
  name        = "${var.name}-nat"
  description = "NAT instance: anything from inside the VPC out to the internet"
  vpc_id      = aws_vpc.this.id
  ingress {
    description = "from inside the VPC"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [var.vpc_cidr]
  }
  egress {
    description = "out to the internet"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"] # the NAT's job
  }
}

locals {
  sg = merge({ for k, g in aws_security_group.this : k => g.id }, { alb = aws_security_group.alb.id })
  # who may talk to whom: name => (group, port, source group)
  ingress_rules = {
    alb-console   = { sg = local.sg.console, port = 80, from = local.sg.alb }
    alb-stream    = { sg = local.sg.stream, port = 8003, from = local.sg.alb }
    alb-mlflow    = { sg = local.sg.mlflow, port = 5000, from = local.sg.alb }
    console-strm  = { sg = local.sg.stream, port = 8003, from = local.sg.console }
    console-mlf   = { sg = local.sg.mlflow, port = 5000, from = local.sg.console }
    lambda-mlflow = { sg = local.sg.mlflow, port = 5000, from = local.sg.lambda }
    gpu-mlflow    = { sg = local.sg.mlflow, port = 5000, from = local.sg.gpu } # MLflow promotion: the production alias
    stream-gpu    = { sg = local.sg.gpu, port = 8080, from = local.sg.stream }
    console-gpu   = { sg = local.sg.gpu, port = 8080, from = local.sg.console }
    console-expl  = { sg = local.sg.gpu, port = 8000, from = local.sg.console }
    mlflow-rds    = { sg = local.sg.rds, port = 5432, from = local.sg.mlflow }
    dataset-rds   = { sg = local.sg.rds, port = 5432, from = local.sg.dataset }
  }
  # the roles that call AWS APIs, ECR or Hugging Face (the GPU host) on their own
  egress_all = ["stream", "console", "mlflow", "gpu", "lambda", "dataset"]
}

resource "aws_vpc_security_group_ingress_rule" "this" {
  #checkov:skip=CKV_AWS_260:every rule here admits another security group, never an address range (Checkov does not follow for_each)
  for_each                     = local.ingress_rules
  security_group_id            = each.value.sg
  referenced_security_group_id = each.value.from
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
  description                  = each.key
}

resource "aws_vpc_security_group_ingress_rule" "endpoints" {
  security_group_id = local.sg.endpoints
  cidr_ipv4         = var.vpc_cidr
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
  description       = "HTTPS from inside the VPC"
}

resource "aws_vpc_security_group_egress_rule" "this" {
  for_each          = toset(local.egress_all)
  security_group_id = local.sg[each.key]
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
  description       = "outbound (AWS APIs, ECR, Hugging Face for the GPU host)"
}
