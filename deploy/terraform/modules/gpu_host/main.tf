# The GPU serving host (F1, F2, F6), when enabled (gpu_host_enabled): one instance of the first of var.instance_types AWS
# has in stock (default g6.xlarge, 1x NVIDIA L4 24 GB, then g5.xlarge, g6e.xlarge) in any of var.subnet_ids, running Docker Compose:
#   scoring    :8080  the Fraud Model API (FastAPI), built on the host from the serving code in S3
#   vllm-scorer vLLM  the run's FP8 student scorer (LLM branch only), dynamic batching
#   explainer  :8000  vLLM, the run's AWQ explainer
#   redis             live features and lists (saved to disk, password from the app secret), compose network only
# Boot: the AWS Deep Learning AMI (NVIDIA driver, Docker, NVIDIA container toolkit) runs user_data once, which installs
# /opt/argus/bin/refresh.sh and two systemd units:
#   argus-serving.service  at boot: secrets -> .env, build the images when the serving code changed, sync the
#                          registered bundles from S3, start the services for the active run (SSM <name>/active-run)
#   argus-models.timer     every 5 min: new bundles from S3; a changed active run restarts the serving services;
#                          both units then ship the audit log's new lines to the audit bucket (scoring-audit/<instance
#                          id>/, argus_api.audit_archive): the only copy of feature vectors, logits, ALLOW explanations
#   argus-drift.timer      daily (MLOPS-02): python -m argus_api.drift --publish inside the scoring container
#                          (CloudWatch DriftPSIMax / DriftPSI; the instance role, hop limit 2, signs the calls)
# The console activates a run through the scoring API; it also writes the SSM parameter so a reboot keeps serving it.
# No SSH: operators use SSM Session Manager (aws ssm start-session --target <instance id>).

data "aws_ssm_parameter" "dlami" {
  count = var.enabled && var.ami_id == "" ? 1 : 0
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
  name               = "${var.name}-gpu-host"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "gpu_ssm" {
  role       = aws_iam_role.gpu.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "gpu" {
  name = "${var.name}-gpu-host"
  role = aws_iam_role.gpu.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    # the registered bundles and the serving code; never the whole bucket (retrain/<run>/env holds a training VM's
    # secrets, handover/ is unverified until the registrar checked it)
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.models_bucket.arn },
    { Effect = "Allow", Action = ["s3:GetObject"], Resource = [for p in ["models", "code"] : "${var.models_bucket.arn}/${p}/*"] },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn },
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = var.app_secret_arn },
    { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = [var.active_run_param.arn, var.code_param.arn] },
    # MLflow promotion (CRD 11, Architecture 5.2): the "production" alias of a candidate makes its run the active run
    { Effect = "Allow", Action = ["ssm:PutParameter"], Resource = var.active_run_param.arn },
    # the dataset archive: the host builds its serving data (feature snapshot, prompts, rules) from it
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.data_bucket.arn },
    { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.data_bucket.arn}/${var.dataset_key}" },
    # FR-API-03 / NFR-11: the audit log's chunks, written only (Object Lock keeps them); never read, never deleted
    { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${var.audit_bucket.arn}/scoring-audit/*" },
    { Effect = "Allow", Action = ["kms:GenerateDataKey"], Resource = var.kms_key_arn },
    { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
    Resource = "${aws_cloudwatch_log_group.gpu.arn}:*" },
    { Effect = "Allow", Action = ["cloudwatch:PutMetricData"], Resource = "*",
    Condition = { StringEquals = { "cloudwatch:namespace" = var.cw_namespace } } },
  ] })
}

resource "aws_iam_instance_profile" "gpu" {
  name = "${var.name}-gpu-host"
  role = aws_iam_role.gpu.name
}

resource "aws_cloudwatch_log_group" "gpu" {
  #checkov:skip=CKV_AWS_338:retention is log_retention_days per environment (cost); audit records live in S3 for 5 years
  name              = "/ec2/${var.name}/gpu-host"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}

locals {
  gpu_compose = templatefile("${path.module}/templates/gpu_compose.yml.tftpl", {
    region       = var.region, log_group = aws_cloudwatch_log_group.gpu.name, vllm_image = var.vllm_image
    cw_namespace = var.cw_namespace, serving = var.serving
  })
  gpu_refresh = templatefile("${path.module}/templates/gpu_refresh.sh.tftpl", {
    region         = var.region, bucket = var.models_bucket.name, secret = var.app_secret_arn
    data_bucket    = var.data_bucket.name, dataset_key = var.dataset_key, audit_bucket = var.audit_bucket.name
    active_param   = var.active_run_param.name, code_param = var.code_param.name
    serving_config = var.serving_config, cw_namespace = var.cw_namespace
    mlflow_url     = var.mlflow_url, model_name = var.model_name
  })
}

# One host, placed by AWS (Capacity Plan: the serving GPU; NFR availability): GPUs sell out per type and zone, so the
# host is not one fixed type in one fixed subnet but an instant EC2 Fleet over every (instance type, subnet) pair,
# tried in order (instance_types first, then subnets): AWS launches the first pair it has in stock, in one call. When
# it has none, the postcondition below fails the apply with a clear message and `ops.py up` tries again (deploy()).
locals {
  ami_id = var.enabled ? (var.ami_id != "" ? var.ami_id : data.aws_ssm_parameter.dlami[0].value) : ""
  # priority 1, 2, ... (the provider drops a priority of 0): types in order of preference, each in every subnet
  placements = [for i, p in setproduct(var.instance_types, var.subnet_ids) : { type = p[0], subnet = p[1], priority = i + 1 }]
}

data "aws_ami" "gpu" {
  #checkov:skip=CKV_AWS_386:the image is named by id (the DLAMI's SSM parameter or ami_id); read only for its root device
  count = var.enabled ? 1 : 0
  filter {
    name   = "image-id"
    values = [local.ami_id]
  }
}

resource "aws_launch_template" "gpu" {
  #checkov:skip=CKV_AWS_341:hop limit 2 so the scoring and drift containers (bridge network, one hop more) reach IMDSv2 for the host role; tokens stay required
  count                  = var.enabled ? 1 : 0
  name                   = "${var.name}-gpu"
  image_id               = local.ami_id
  ebs_optimized          = true
  update_default_version = true
  iam_instance_profile { name = aws_iam_instance_profile.gpu.name }
  monitoring { enabled = true } # 1-minute EC2 metrics: the status-check alarm reacts in minutes
  network_interfaces {
    device_index                = 0
    security_groups             = [var.security_group_id]
    associate_public_ip_address = var.assign_public_ip # outbound only (images, Hugging Face); the group accepts nothing from the internet
    delete_on_termination       = true
  }
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2 # the scoring container's drift job publishes CloudWatch metrics with the instance role
  }
  block_device_mappings {
    device_name = data.aws_ami.gpu[0].root_device_name
    ebs {
      volume_type           = "gp3"
      volume_size           = var.root_gb
      encrypted             = true
      delete_on_termination = true
    }
  }
  user_data = base64gzip(templatefile("${path.module}/templates/gpu_user_data.sh.tftpl", {
    compose = local.gpu_compose, refresh = local.gpu_refresh, drift_time = var.drift_time
  }))
  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.name}-gpu" }
  }
  tag_specifications {
    resource_type = "volume"
    tags          = { Name = "${var.name}-gpu" }
  }
  lifecycle { ignore_changes = [image_id] } # a newer AMI is picked up on the next replacement, not by itself
}

# What the host is: a change (boot script -> template version, the type list, the subnets, spot) means a fresh host,
# like user_data_replace_on_change on a single instance (the models come back from S3).
resource "terraform_data" "gpu_spec" {
  count = var.enabled ? 1 : 0
  input = { template_version = aws_launch_template.gpu[0].latest_version, placements = local.placements, spot = var.spot }
}

resource "aws_ec2_fleet" "gpu" {
  count               = var.enabled ? 1 : 0
  type                = "instant"
  terminate_instances = true # destroying or replacing the fleet terminates its host
  target_capacity_specification {
    default_target_capacity_type = var.spot ? "spot" : "on-demand"
    total_target_capacity        = 1
  }
  on_demand_options {
    allocation_strategy = "prioritized"
    # the provider always sends a minimum target capacity, which AWS accepts only with a single instance type: one
    # host is one type anyway (AWS still picks which type and subnet from the overrides); minimum 1 = all or nothing
    single_instance_type = true
    min_target_capacity  = 1
  }
  dynamic "spot_options" {
    for_each = var.spot ? [1] : []
    content { allocation_strategy = "capacityOptimizedPrioritized" } # same order of preference; interrupted = terminated
  }
  launch_template_config {
    launch_template_specification {
      launch_template_id = aws_launch_template.gpu[0].id
      version            = aws_launch_template.gpu[0].latest_version
    }
    dynamic "override" {
      for_each = local.placements
      content {
        instance_type = override.value.type
        subnet_id     = override.value.subnet
        priority      = override.value.priority
      }
    }
  }
  tags = { Name = "${var.name}-gpu" }
  lifecycle {
    replace_triggered_by = [terraform_data.gpu_spec[0]]
    postcondition {
      condition     = try(length(flatten(self.fleet_instance_set[*].instance_ids)) > 0, false)
      error_message = "NO_GPU_CAPACITY: AWS has none of ${join(", ", var.instance_types)} in stock in the host's subnets right now. python deploy/ops.py up tries again (ARGUS_GPU_WAIT_MIN); by hand: run up again later."
    }
  }
  depends_on = [terraform_data.egress_ready]
}

data "aws_instance" "gpu" {
  count       = var.enabled ? 1 : 0
  instance_id = one(flatten(aws_ec2_fleet.gpu[0].fleet_instance_set[*].instance_ids)) # the postcondition: exactly one
}

# the host downloads images and models at boot: it starts once its outbound path (S3 endpoint, NAT route) exists
resource "terraform_data" "egress_ready" {
  input = var.egress_ready
}
