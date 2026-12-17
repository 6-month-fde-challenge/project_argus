# The GPU serving host (F1, F2, F6): one g6.xlarge (1x NVIDIA L4 24 GB) running Docker Compose:
#   scoring    :8080  the Fraud Model API (FastAPI), built on the host from the serving code in S3
#   vllm-scorer vLLM  the run's FP8 student scorer (LLM branch only), dynamic batching
#   explainer  :8000  vLLM, the run's AWQ explainer
#   redis             live features and lists (saved to disk, password from the app secret), compose network only
# Boot: the AWS Deep Learning AMI (NVIDIA driver, Docker, NVIDIA container toolkit) runs user_data once, which installs
# /opt/argus/bin/refresh.sh and two systemd units:
#   argus-serving.service  at boot: secrets -> .env, build the images when the serving code changed, sync the
#                          registered bundles from S3, start the services for the active run (SSM <name>/active-run)
#   argus-models.timer     every 5 min: new bundles from S3; a changed active run restarts the serving services
#   argus-drift.timer      daily (MLOPS-02): python -m argus_api.drift --publish inside the scoring container
#                          (CloudWatch DriftPSIMax / DriftPSI; the instance role, hop limit 2, signs the calls)
# The console activates a run through the scoring API; it also writes the SSM parameter so a reboot keeps serving it.
# No SSH: operators use SSM Session Manager (aws ssm start-session --target <instance id>).

data "aws_ssm_parameter" "dlami" {
  count = var.gpu_host_enabled && var.gpu_ami_id == "" ? 1 : 0
  name  = "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-amazon-linux-2023/latest/ami-id"
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "gpu" {
  name               = "${local.name}-gpu-host"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "gpu_ssm" {
  role       = aws_iam_role.gpu.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "gpu" {
  name = "${local.name}-gpu-host"
  role = aws_iam_role.gpu.id
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(local.models_read, [
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.app.arn },
    { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = [aws_ssm_parameter.active_run.arn, aws_ssm_parameter.serving_code.arn] },
    { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
    Resource = "${aws_cloudwatch_log_group.gpu.arn}:*" },
    local.put_metrics,
  ]) })
}

resource "aws_iam_instance_profile" "gpu" {
  name = "${local.name}-gpu-host"
  role = aws_iam_role.gpu.name
}

resource "aws_cloudwatch_log_group" "gpu" {
  name              = "/ec2/${local.name}/gpu-host"
  retention_in_days = var.log_retention_days
}

locals {
  gpu_compose = templatefile("${path.module}/templates/gpu_compose.yml.tftpl", {
    region       = var.region, log_group = aws_cloudwatch_log_group.gpu.name, vllm_image = var.vllm_image
    cw_namespace = local.cw_namespace
  })
  gpu_refresh = templatefile("${path.module}/templates/gpu_refresh.sh.tftpl", {
    region         = var.region, bucket = aws_s3_bucket.this["models"].bucket, secret = aws_secretsmanager_secret.app.arn
    active_param   = local.ssm_active, code_param = aws_ssm_parameter.serving_code.name
    serving_config = var.serving_config, cw_namespace = local.cw_namespace
  })
}

resource "aws_instance" "gpu" {
  count                       = var.gpu_host_enabled ? 1 : 0
  ami                         = var.gpu_ami_id != "" ? var.gpu_ami_id : data.aws_ssm_parameter.dlami[0].value
  instance_type               = var.gpu_instance_type
  subnet_id                   = local.app_subnets[0]
  vpc_security_group_ids      = [aws_security_group.gpu.id]
  associate_public_ip_address = local.public_ip # outbound only (images, Hugging Face); the group accepts nothing from the internet
  iam_instance_profile        = aws_iam_instance_profile.gpu.name
  monitoring                  = false
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2 # the scoring container's drift job publishes CloudWatch metrics with the instance role
  }
  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.gpu_root_gb
    encrypted             = true
    delete_on_termination = true
  }
  dynamic "instance_market_options" {
    for_each = var.gpu_spot ? [1] : []
    content {
      market_type = "spot"
      spot_options {
        spot_instance_type             = "persistent"
        instance_interruption_behavior = "stop"
      }
    }
  }
  user_data_base64 = base64gzip(templatefile("${path.module}/templates/gpu_user_data.sh.tftpl", {
    compose = local.gpu_compose, refresh = local.gpu_refresh, drift_time = var.drift_time
  }))
  user_data_replace_on_change = true # a changed boot script means a fresh host (the models come back from S3)
  tags                        = { Name = "${local.name}-gpu" }
  lifecycle { ignore_changes = [ami] } # a newer AMI is picked up on the next replacement, not by itself
  depends_on = [aws_route.private_nat, aws_vpc_endpoint.s3]
}
