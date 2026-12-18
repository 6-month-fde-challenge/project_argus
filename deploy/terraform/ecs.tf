# ECS Fargate (no servers to manage) + ECR + Cloud Map:
#   stream   :8003  simulated Payment API: Kinesis producer + scorer calling the Fraud Model API on the GPU host,
#                   payment outcomes back to it (F2), analytics API under /live
#   console  :80    the admin console: frontend (nginx) + platform (FastAPI) in one task, behind the ALB + Cognito
#   mlflow   :5000  tracking server + model registry (RDS PostgreSQL, artefacts in the model bucket), under /mlflow
# The daily drift job (MLOPS-02) runs on the GPU host (gpu.tf, argus-drift.timer), next to the scoring audit log.
# Services find each other by name: <service>.<name>.local (Cloud Map private DNS). The GPU host is reached by its private
# IP, which Terraform passes to the tasks; a replaced instance gets a new IP and the tasks are updated with it.

locals {
  ecr_repos    = toset(["stream", "platform", "frontend", "mlflow"])
  cw_namespace = "Argus/${var.environment}"
  dns          = "${local.name}.local"
  gpu_ip       = var.gpu_host_enabled ? aws_instance.gpu[0].private_ip : ""
  scoring_url  = var.scoring_url_override != "" ? var.scoring_url_override : (local.gpu_ip == "" ? "" : "http://${local.gpu_ip}:8080")
  mlflow_url   = "http://mlflow.${local.dns}:5000/mlflow" # MLflow runs with --static-prefix /mlflow (the ALB path)
  stream_url   = "http://stream.${local.dns}:8003"
  ssm_active   = "/${local.name}/active-run"
  image        = { for r in local.ecr_repos : r => "${aws_ecr_repository.this[r].repository_url}:${var.image_tag}" }
}

resource "aws_ecr_repository" "this" {
  for_each             = local.ecr_repos
  name                 = "${local.name}/${each.key}"
  image_tag_mutability = "MUTABLE"
  force_delete         = true # `ops.py down` removes the images too
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy = jsonencode({ rules = [{
    rulePriority = 1, description = "keep the last 10 images"
    selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
    action       = { type = "expire" }
  }] })
}

# which run the GPU host serves (the console writes it on activation; ops.py serve too). "none" = nothing live yet.
resource "aws_ssm_parameter" "active_run" {
  name  = local.ssm_active
  type  = "String"
  value = "none"
  lifecycle { ignore_changes = [value] }
}

# The code tarball (training/, scoring_api/, deploy/, docker-compose.yml) that `ops.py deploy` uploads to
# s3://<model bucket>/code/argus-<tag>.tar.gz: the GPU host builds its images from it when the key changes, the retrain
# Lambda hands it to the training VM. "none" until the first deploy.
resource "aws_ssm_parameter" "serving_code" {
  name  = "/${local.name}/code"
  type  = "String"
  value = "none"
  lifecycle { ignore_changes = [value] } # ops.py deploy owns the value
}

# ---------------------------------------------------------------- IAM
data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${local.name}-task-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  name = "${local.name}-secrets"
  role = aws_iam_role.execution.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.app.arn },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = aws_kms_key.this.arn },
  ] })
}

locals {
  ecs_exec = { Effect = "Allow", Resource = "*", Action = [ # ECS Exec (aws ecs execute-command) for debugging
  "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"] }
  put_metrics = { Effect = "Allow", Action = ["cloudwatch:PutMetricData"], Resource = "*",
  Condition = { StringEquals = { "cloudwatch:namespace" = local.cw_namespace } } }
  # the console syncs models/; the GPU host also reads code/ and data/. Never the whole bucket: retrain/<run>/env holds
  # a training VM's secrets, and handover/ is unverified until the registrar checked it
  models_read = [
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.this["models"].arn },
    { Effect = "Allow", Action = ["s3:GetObject"], Resource = [for p in ["models", "code", "data"] : "${aws_s3_bucket.this["models"].arn}/${p}/*"] },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = aws_kms_key.this.arn },
  ]
  task_policies = {
    stream = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.this["data"].arn },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.this["data"].arn}/*" },
      { Effect = "Allow", Action = ["sns:Publish"], Resource = aws_sns_topic.actions.arn },
      { Effect = "Allow", Resource = [for s in aws_kinesis_stream.this : s.arn], Action = [
        "kinesis:PutRecord", "kinesis:PutRecords", "kinesis:GetRecords", "kinesis:GetShardIterator",
      "kinesis:DescribeStreamSummary", "kinesis:DescribeStream", "kinesis:ListShards"] },
      { Effect = "Allow", Action = ["kms:GenerateDataKey", "kms:Decrypt"], Resource = "*",
      Condition = { StringEquals = { "kms:ViaService" = "kinesis.${var.region}.amazonaws.com" } } },
      local.put_metrics, local.ecs_exec,
    ]
    console = concat(local.models_read, [
      # the progress of runs still training (live_upload.sh on the VM): the live/ folders only, never a hand-over
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.this["models"].arn}/handover/*/live/*" },
      { Effect = "Allow", Action = ["ssm:GetParameter", "ssm:PutParameter"], Resource = aws_ssm_parameter.active_run.arn },
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = aws_lambda_function.retrain.arn },
      { Effect = "Allow", Action = ["cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms"], Resource = "*" },
      # "apply the active run now" on the GPU host (it also picks it up within 5 minutes by itself)
      { Effect = "Allow", Action = ["ssm:SendCommand"], Resource = concat(["arn:aws:ssm:${var.region}::document/AWS-RunShellScript"],
      var.gpu_host_enabled ? [aws_instance.gpu[0].arn] : []) },
      { Effect = "Allow", Action = ["ssm:GetCommandInvocation"], Resource = "*" },
      local.ecs_exec,
    ])
    mlflow = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.this["models"].arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], Resource = "${aws_s3_bucket.this["models"].arn}/mlflow/*" },
      { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = aws_kms_key.this.arn },
      local.ecs_exec,
    ]
  }
}

resource "aws_iam_role" "task" {
  for_each           = local.task_policies
  name               = "${local.name}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "task" {
  for_each = local.task_policies
  name     = "${local.name}-${each.key}"
  role     = aws_iam_role.task[each.key].id
  policy   = jsonencode({ Version = "2012-10-17", Statement = each.value })
}

# ---------------------------------------------------------------- cluster, service discovery, logs
resource "aws_cloudwatch_log_group" "container_insights" { # created up front so `destroy` removes it too
  name              = "/aws/ecs/containerinsights/${local.name}/performance"
  retention_in_days = 1
}

resource "aws_ecs_cluster" "this" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
  depends_on = [aws_cloudwatch_log_group.container_insights]
}

resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]
  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }
}

resource "aws_service_discovery_private_dns_namespace" "this" {
  name = local.dns
  vpc  = aws_vpc.this.id
}

resource "aws_service_discovery_service" "this" {
  for_each = toset(["stream", "mlflow"])
  name     = each.key
  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.this.id
    routing_policy = "MULTIVALUE"
    dns_records {
      ttl  = 10
      type = "A"
    }
  }
  force_destroy = true
}

resource "aws_cloudwatch_log_group" "ecs" {
  for_each          = toset(["stream", "console", "mlflow"])
  name              = "/ecs/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

locals {
  logs = { for k, g in aws_cloudwatch_log_group.ecs : k => {
    logDriver = "awslogs"
    options   = { awslogs-group = g.name, awslogs-region = var.region, awslogs-stream-prefix = k }
  } }
  http_check = { for name, url in {
    stream   = "http://localhost:8003/live/health", platform = "http://localhost:8090/api/v1/health"
    mlflow   = "http://localhost:5000/mlflow/" } : name => {
    command  = ["CMD-SHELL", "python -c \"import urllib.request; urllib.request.urlopen('${url}')\""]
    interval = 30, timeout = 5, retries = 3, startPeriod = 90
  } }
  spot_strategy = var.fargate_spot ? "FARGATE_SPOT" : "FARGATE"
}

# ---------------------------------------------------------------- stream
locals {
  stream_service = "${local.name}-stream"
  stream_env = {
    AWS_REGION          = var.region, KINESIS_ENABLED = "1"
    STREAM_TRANSACTIONS = aws_kinesis_stream.this["transactions"].name
    STREAM_DECISIONS    = aws_kinesis_stream.this["decisions"].name
    SCORING_URL         = local.scoring_url, SCORING_TIMEOUT_S = tostring(var.scoring_timeout_s)
    SCORING_DEADLINE_MS = tostring(var.scoring_deadline_ms)
    CW_NAMESPACE        = local.cw_namespace, SNS_ACTIONS_TOPIC_ARN = aws_sns_topic.actions.arn
    STORE_PATH          = "/data/argus_stream.db", AUTO_START = "0"
    EVENTS_PER_SEC      = tostring(var.events_per_sec), FRAUD_RATE = tostring(var.fraud_rate)
    PRODUCER_SOURCE     = var.producer_source, BATCH_SIZE = tostring(var.stream_batch_size)
    DATASET_URI         = "s3://${aws_s3_bucket.this["data"].bucket}/holdout/"
  }
}

resource "aws_ecs_task_definition" "stream" {
  family                   = local.stream_service
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.stream_cpu
  memory                   = var.stream_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["stream"].arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  container_definitions = jsonencode([{
    name         = "stream"
    image        = local.image["stream"]
    essential    = true
    portMappings = [{ containerPort = 8003, protocol = "tcp" }]
    environment  = [for k, v in local.stream_env : { name = k, value = v }]
    secrets = [{ name = "ARGUS_SCORING_TOKEN", valueFrom = local.app_key["ARGUS_SCORING_TOKEN"] },
    { name = "CONTROL_API_KEY", valueFrom = local.app_key["ARGUS_STREAM_CONTROL_KEY"] }]
    linuxParameters  = { initProcessEnabled = true }
    stopTimeout      = 30
    healthCheck      = local.http_check["stream"]
    logConfiguration = local.logs["stream"]
  }])
}

resource "aws_ecs_service" "stream" {
  name            = local.stream_service
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.stream.arn
  desired_count   = 1 # one scorer owns the analytics store (rebuilt from the decisions stream on restart)
  launch_type     = "FARGATE"
  # stop the old task before the new one starts: two scorers never write analytics at the same time
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  enable_execute_command             = true
  health_check_grace_period_seconds  = 120
  network_configuration {
    subnets          = local.app_subnets
    security_groups  = [aws_security_group.stream.id]
    assign_public_ip = local.public_ip
  }
  service_registries { registry_arn = aws_service_discovery_service.this["stream"].arn }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.this["stream"].arn
    container_name   = "stream"
    container_port   = 8003
  }
  depends_on = [aws_lb_listener.https, aws_iam_role_policy.task, aws_kinesis_stream.this]
}

# ---------------------------------------------------------------- admin console (frontend + platform, one task)
locals {
  console_host = var.domain_name != "" ? var.domain_name : aws_lb.this.dns_name
  console_url  = "https://${local.console_host}"
  platform_env = {
    ARGUS_DEPLOYMENT           = "aws"
    ARGUS_AUTH                 = var.enable_login ? "alb-cognito" : "none"
    ARGUS_ALB_ARN              = aws_lb.this.arn # the signer of x-amzn-oidc-data
    ARGUS_COGNITO_USER_POOL_ID = aws_cognito_user_pool.this.id
    ARGUS_COGNITO_CLIENT_ID    = aws_cognito_user_pool_client.alb.id
    ARGUS_COGNITO_DOMAIN       = "${aws_cognito_user_pool_domain.this.domain}.auth.${var.region}.amazoncognito.com"
    ARGUS_PUBLIC_URL           = local.console_url
    AWS_REGION                 = var.region
    AWS_DEFAULT_REGION         = var.region
    ARGUS_SCORING_URL          = local.scoring_url
    ARGUS_EXPLAINER_URL        = local.gpu_ip == "" ? "" : "http://${local.gpu_ip}:8000"
    ARGUS_MLFLOW_URL           = local.mlflow_url # includes the /mlflow prefix (MLflow runs with --static-prefix /mlflow)
    ARGUS_MLFLOW_PUBLIC_URL    = "/mlflow"
    ARGUS_STREAM_URL           = local.stream_url
    ARGUS_CORS_ORIGINS         = jsonencode([local.console_url])
    ARGUS_OUTPUTS_DIR          = "/workspace/outputs"
    ARGUS_PLATFORM_STATE_DIR   = "/workspace/state"
    ARGUS_MODEL_BUCKET         = aws_s3_bucket.this["models"].bucket
    ARGUS_ACTIVE_RUN_PARAM     = local.ssm_active
    ARGUS_RETRAIN_FUNCTION     = aws_lambda_function.retrain.function_name
    ARGUS_GPU_INSTANCE_ID      = var.gpu_host_enabled ? aws_instance.gpu[0].id : ""
    ARGUS_CW_NAMESPACE         = local.cw_namespace
  }
}

resource "aws_ecs_task_definition" "console" {
  family                   = "${local.name}-console"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.console_cpu
  memory                   = var.console_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["console"].arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  # outputs: the registered runs' small files (reports, metrics, bundle.json), synced from S3 by the sidecar;
  # state: the platform's own files (jobs, approvals). Both are task storage: gone with the task, rebuilt from S3.
  volume { name = "outputs" }
  volume { name = "state" }
  container_definitions = jsonencode([
    {
      name       = "outputs-sync"
      image      = var.aws_cli_image
      essential  = false
      entryPoint = ["sh", "-c"]
      # registered runs (models/) and runs still training on Hyperstack (handover/<run>/live/), every 60 s
      command          = [templatefile("${path.module}/templates/outputs_sync.sh", {})]
      environment      = [{ name = "AWS_REGION", value = var.region }, { name = "BUCKET", value = aws_s3_bucket.this["models"].bucket }]
      mountPoints      = [{ sourceVolume = "outputs", containerPath = "/workspace/outputs" }]
      logConfiguration = local.logs["console"]
    },
    {
      name        = "platform"
      image       = local.image["platform"]
      essential   = true
      environment = [for k, v in local.platform_env : { name = k, value = v }]
      secrets = [for k in ["ARGUS_SCORING_TOKEN", "ARGUS_SCORING_ADMIN_TOKEN", "ARGUS_STREAM_CONTROL_KEY"] :
      { name = k, valueFrom = local.app_key[k] }]
      mountPoints = [
        { sourceVolume = "outputs", containerPath = "/workspace/outputs", readOnly = true },
        { sourceVolume = "state", containerPath = "/workspace/state" },
      ]
      healthCheck      = local.http_check["platform"]
      logConfiguration = local.logs["console"]
    },
    {
      # nginx proxies /api to the platform: in one Fargate task the containers share localhost, so the compose
      # service name (platform:8090) in nginx.conf becomes 127.0.0.1:8090
      name         = "frontend"
      image        = local.image["frontend"]
      essential    = true
      portMappings = [{ containerPort = 80, protocol = "tcp" }]
      command = ["sh", "-c", join(" ", [
        "sed -i 's#http://platform:8090#http://127.0.0.1:8090#g' /etc/nginx/conf.d/default.conf",
      "&& exec nginx -g 'daemon off;'"])]
      dependsOn        = [{ containerName = "platform", condition = "HEALTHY" }]
      logConfiguration = local.logs["console"]
    },
  ])
}

resource "aws_ecs_service" "console" {
  name                              = "${local.name}-console"
  cluster                           = aws_ecs_cluster.this.id
  task_definition                   = aws_ecs_task_definition.console.arn
  desired_count                     = 1
  enable_execute_command            = true
  health_check_grace_period_seconds = 180
  capacity_provider_strategy {
    capacity_provider = local.spot_strategy
    weight            = 1
  }
  network_configuration {
    subnets          = local.app_subnets
    security_groups  = [aws_security_group.console.id]
    assign_public_ip = local.public_ip
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.this["console"].arn
    container_name   = "frontend"
    container_port   = 80
  }
  depends_on = [aws_lb_listener.https, aws_iam_role_policy.task, aws_ecs_cluster_capacity_providers.this]
}

# ---------------------------------------------------------------- MLflow (tracking + registry)
resource "aws_ecs_task_definition" "mlflow" {
  family                   = "${local.name}-mlflow"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.mlflow_cpu
  memory                   = var.mlflow_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["mlflow"].arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  container_definitions = jsonencode([{
    name         = "mlflow"
    image        = local.image["mlflow"]
    essential    = true
    portMappings = [{ containerPort = 5000, protocol = "tcp" }]
    environment = [
      { name = "DB_HOST", value = aws_db_instance.mlflow.address },
      { name = "ARTIFACTS", value = "s3://${aws_s3_bucket.this["models"].bucket}/mlflow" },
      { name = "AWS_DEFAULT_REGION", value = var.region },
      # MLflow 3 also starts a background job runner (GenAI jobs; unused here): off, so the task fits var.mlflow_memory
      { name = "MLFLOW_SERVER_ENABLE_JOB_EXECUTION", value = "false" },
    ]
    secrets = [{ name = "DB_PASSWORD", valueFrom = local.app_key["MLFLOW_DB_PASSWORD"] }]
    command = ["sh", "-c", join(" ", [
      "exec mlflow server --host 0.0.0.0 --port 5000 --workers ${var.mlflow_workers} --static-prefix /mlflow",
      "--backend-store-uri \"postgresql://mlflow:$DB_PASSWORD@$DB_HOST:5432/mlflow\"",
      "--artifacts-destination \"$ARTIFACTS\" --serve-artifacts",
    "--allowed-hosts '*' --cors-allowed-origins '${local.console_url}' --x-frame-options NONE"])]
    healthCheck      = local.http_check["mlflow"]
    logConfiguration = local.logs["mlflow"]
  }])
}

resource "aws_ecs_service" "mlflow" {
  name                              = "${local.name}-mlflow"
  cluster                           = aws_ecs_cluster.this.id
  task_definition                   = aws_ecs_task_definition.mlflow.arn
  desired_count                     = 1
  enable_execute_command            = true
  health_check_grace_period_seconds = 180
  capacity_provider_strategy {
    capacity_provider = local.spot_strategy
    weight            = 1
  }
  network_configuration {
    subnets          = local.app_subnets
    security_groups  = [aws_security_group.mlflow.id]
    assign_public_ip = local.public_ip
  }
  service_registries { registry_arn = aws_service_discovery_service.this["mlflow"].arn }
  load_balancer {
    target_group_arn = aws_lb_target_group.this["mlflow"].arn
    container_name   = "mlflow"
    container_port   = 5000
  }
  depends_on = [aws_lb_listener.https, aws_iam_role_policy.task, aws_ecs_cluster_capacity_providers.this]
}

# ---------------------------------------------------------------- EventBridge Scheduler role (lambda.tf schedules)
data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

resource "aws_iam_role_policy" "scheduler" {
  name = "${local.name}-scheduler"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = [aws_lambda_function.retrain.arn, aws_lambda_function.weekly_report.arn] },
  ] })
}
