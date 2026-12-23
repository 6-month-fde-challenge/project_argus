# The services: ECS Fargate (no servers to manage) + Cloud Map:
#   stream   :8003  simulated Payment API: Kinesis producer + scorer calling the Fraud Model API on the GPU host,
#                   payment outcomes back to it (F2), analytics API under /live
#   console  :80    the admin console: frontend (nginx) + platform (FastAPI) in one task, behind the ALB + Cognito
#   mlflow   :5000  tracking server + model registry (RDS PostgreSQL, artefacts in the model bucket), under /mlflow
# The daily drift job (MLOPS-02) runs on the GPU host (gpu_host module, argus-drift.timer), next to the scoring audit log.
# Services find each other by name: <service>.<name>.local (Cloud Map private DNS). The GPU host is reached by its private
# IP, which Terraform passes to the tasks; a replaced instance gets a new IP and the tasks are updated with it.

locals {
  image      = { for r, url in var.repository_urls : r => "${url}:${var.image_tag}" }
  stream_url = "http://stream.${var.dns_namespace}:8003"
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
  name               = "${var.name}-task-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  name = "${var.name}-secrets"
  role = aws_iam_role.execution.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = var.app_secret_arn },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn },
  ] })
}

locals {
  ecs_exec = { Effect = "Allow", Resource = "*", Action = [ # ECS Exec (aws ecs execute-command) for debugging
  "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"] }
  put_metrics = { Effect = "Allow", Action = ["cloudwatch:PutMetricData"], Resource = "*",
  Condition = { StringEquals = { "cloudwatch:namespace" = var.cw_namespace } } }
  # the console syncs models/ and code/. Never the whole bucket: retrain/<run>/env holds a training VM's secrets, and
  # handover/ is unverified until the registrar checked it
  models_read = [
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.models_bucket.arn },
    { Effect = "Allow", Action = ["s3:GetObject"], Resource = [for p in ["models", "code"] : "${var.models_bucket.arn}/${p}/*"] },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn },
  ]
  task_policies = {
    stream = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.data_bucket.arn },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.data_bucket.arn}/holdout/*" }, # never the dataset
      { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn },                     # the data bucket's key
      { Effect = "Allow", Action = ["sns:Publish"], Resource = var.actions_topic_arn },
      { Effect = "Allow", Resource = var.kinesis.arns, Action = [
        "kinesis:PutRecord", "kinesis:PutRecords", "kinesis:GetRecords", "kinesis:GetShardIterator",
      "kinesis:DescribeStreamSummary", "kinesis:DescribeStream", "kinesis:ListShards"] },
      { Effect = "Allow", Action = ["kms:GenerateDataKey", "kms:Decrypt"], Resource = "*",
      Condition = { StringEquals = { "kms:ViaService" = "kinesis.${var.region}.amazonaws.com" } } },
      local.put_metrics, local.ecs_exec,
    ]
    console = concat(local.models_read, [
      # the progress of runs still training (live_upload.sh on the VM): the live/ folders only, never a hand-over
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.models_bucket.arn}/handover/*/live/*" },
      # the platform's own state (approvals, jobs, change log): restored at start, saved every minute; its prefix only
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${var.models_bucket.arn}/console-state/*" },
      { Effect = "Allow", Action = ["kms:GenerateDataKey"], Resource = var.kms_key_arn },
      # the dataset's reference files and validation transactions (the Dataset page, the scoring samples)
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.data_bucket.arn },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.data_bucket.arn}/dataset/*" },
      { Effect = "Allow", Action = ["ssm:GetParameter", "ssm:PutParameter"], Resource = var.active_run_param.arn },
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = [for f in ["retrain", "dataset", "registrar"] : var.functions[f].arn] },
      # "apply the active run now" on the GPU host (it also picks it up within 5 minutes by itself)
      { Effect = "Allow", Action = ["ssm:SendCommand"], Resource = concat(["arn:aws:ssm:${var.region}::document/AWS-RunShellScript"],
      var.gpu_host.arn != "" ? [var.gpu_host.arn] : []) },
      { Effect = "Allow", Action = ["ssm:GetCommandInvocation"], Resource = "*" },
      local.ecs_exec,
    ])
    mlflow = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.models_bucket.arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], Resource = "${var.models_bucket.arn}/mlflow/*" },
      { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = var.kms_key_arn },
      local.ecs_exec,
    ]
  }
}

resource "aws_iam_role" "task" {
  for_each           = local.task_policies
  name               = "${var.name}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "task" {
  #checkov:skip=CKV_AWS_355:"*" only where AWS has no resource-level permissions (ECS Exec channels, CloudWatch metrics, SSM command results)
  #checkov:skip=CKV_AWS_290:ECS Exec, metrics and SSM results have no resource-level permissions; PutMetricData is limited to the stack's namespace by a condition
  for_each = local.task_policies
  name     = "${var.name}-${each.key}"
  role     = aws_iam_role.task[each.key].id
  policy   = jsonencode({ Version = "2012-10-17", Statement = each.value })
}

# a target group can take tasks only once the HTTPS listener forwards to it (edge module)
resource "terraform_data" "listener_ready" {
  input = var.edge.https_listener_arn
}

# ---------------------------------------------------------------- cluster, service discovery, logs
resource "aws_cloudwatch_log_group" "container_insights" { # created up front so `destroy` removes it too
  #checkov:skip=CKV_AWS_338:performance samples: the dashboards read the aggregated metrics, the raw samples are kept 1 day
  name              = "/aws/ecs/containerinsights/${var.name}/performance"
  retention_in_days = 1
  kms_key_id        = var.kms_key_arn
}

resource "aws_ecs_cluster" "this" {
  name = var.name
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
  name = var.dns_namespace
  vpc  = var.vpc_id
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
  #checkov:skip=CKV_AWS_338:retention is log_retention_days per environment (cost); the decisions' audit record is the S3 archive
  for_each          = toset(["stream", "console", "mlflow"])
  name              = "/ecs/${var.name}/${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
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
  stream_service = "${var.name}-stream"
  stream_env = {
    AWS_REGION          = var.region, KINESIS_ENABLED = "1"
    STREAM_TRANSACTIONS = var.kinesis.names["transactions"]
    STREAM_DECISIONS    = var.kinesis.names["decisions"]
    SCORING_URL         = var.scoring_url, SCORING_TIMEOUT_S = tostring(var.stream.scoring_timeout_s)
    SCORING_DEADLINE_MS = tostring(var.stream.scoring_deadline_ms)
    CW_NAMESPACE        = var.cw_namespace, SNS_ACTIONS_TOPIC_ARN = var.actions_topic_arn
    STORE_PATH          = "/data/argus_stream.db", AUTO_START = "0"
    EVENTS_PER_SEC      = tostring(var.stream.events_per_sec), FRAUD_RATE = tostring(var.stream.fraud_rate)
    PRODUCER_SOURCE     = var.stream.producer_source, BATCH_SIZE = tostring(var.stream.batch_size)
    DATASET_URI         = "s3://${var.data_bucket.name}/holdout/"
  }
}

resource "aws_ecs_task_definition" "stream" {
  #checkov:skip=CKV_AWS_336:the apps write caches and temporary files (Python, nginx, MLflow); their data lives in volumes and S3
  family                   = local.stream_service
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.sizes.stream.cpu
  memory                   = var.sizes.stream.memory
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
    secrets = [{ name = "ARGUS_SCORING_TOKEN", valueFrom = var.app_secret_refs["ARGUS_SCORING_TOKEN"] },
    { name = "CONTROL_API_KEY", valueFrom = var.app_secret_refs["ARGUS_STREAM_CONTROL_KEY"] }]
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
    subnets          = var.subnet_ids
    security_groups  = [var.security_group_ids.stream]
    assign_public_ip = var.assign_public_ip
  }
  service_registries { registry_arn = aws_service_discovery_service.this["stream"].arn }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  load_balancer {
    target_group_arn = var.edge.target_group_arns["stream"]
    container_name   = "stream"
    container_port   = 8003
  }
  depends_on = [terraform_data.listener_ready, aws_iam_role_policy.task]
}

# ---------------------------------------------------------------- admin console (frontend + platform, one task)
locals {
  platform_env = {
    ARGUS_DEPLOYMENT           = "aws"
    ARGUS_AUTH                 = var.enable_login ? "alb-cognito" : "none"
    ARGUS_ALB_ARN              = var.edge.alb_arn # the signer of x-amzn-oidc-data
    ARGUS_COGNITO_USER_POOL_ID = var.edge.cognito.user_pool_id
    ARGUS_COGNITO_CLIENT_ID    = var.edge.cognito.client_id
    ARGUS_COGNITO_DOMAIN       = var.edge.cognito.domain
    ARGUS_PUBLIC_URL           = var.edge.console_url
    AWS_REGION                 = var.region
    AWS_DEFAULT_REGION         = var.region
    ARGUS_SCORING_URL          = var.scoring_url
    ARGUS_EXPLAINER_URL        = var.gpu_host.private_ip == "" ? "" : "http://${var.gpu_host.private_ip}:8000"
    ARGUS_MLFLOW_URL           = var.mlflow_url # includes the /mlflow prefix (MLflow runs with --static-prefix /mlflow)
    ARGUS_MLFLOW_PUBLIC_URL    = "/mlflow"
    ARGUS_STREAM_URL           = local.stream_url
    ARGUS_CORS_ORIGINS         = jsonencode([var.edge.console_url])
    ARGUS_OUTPUTS_DIR          = "/workspace/outputs"
    ARGUS_PLATFORM_STATE_DIR   = "/workspace/state"
    ARGUS_MODEL_BUCKET         = var.models_bucket.name
    ARGUS_ACTIVE_RUN_PARAM     = var.active_run_param.name
    ARGUS_RETRAIN_FUNCTION     = var.functions.retrain.name
    ARGUS_DATASET_FUNCTION     = var.functions.dataset.name
    ARGUS_REGISTRAR_FUNCTION   = var.functions.registrar.name
    ARGUS_GPU_INSTANCE_ID      = var.gpu_host.instance_id
    ARGUS_CW_NAMESPACE         = var.cw_namespace
  }
}

resource "aws_ecs_task_definition" "console" {
  #checkov:skip=CKV_AWS_336:the apps write caches and temporary files (Python, nginx, MLflow); their data lives in volumes and S3
  family                   = "${var.name}-console"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.sizes.console.cpu
  memory                   = var.sizes.console.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task["console"].arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  # outputs: the registered runs' small files (reports, metrics, bundle.json), synced from S3 by the sidecar;
  # data: the dataset's reference files (the Dataset page, the scoring samples), synced from the data bucket;
  # state: the platform's own files (jobs, approvals, the change log), restored from s3://<models>/console-state/ before
  # the platform starts and saved back every 60 s and at stop, so a redeploy or a Spot replacement keeps them.
  # All task storage: gone with the task, rebuilt from S3.
  volume { name = "outputs" }
  volume { name = "data" }
  volume { name = "state" }
  container_definitions = jsonencode([
    {
      # runs once and exits; a failed restore stops the task (ECS starts another) rather than open an empty console
      # whose saves would then overwrite the history
      name       = "state-restore"
      image      = var.aws_cli_image
      essential  = false
      entryPoint = ["sh", "-c"]
      command = [join(" ", ["aws s3 sync \"s3://$BUCKET/console-state/\" /workspace/state/ --exclude '*'",
      "--include '*.json' --include '*.jsonl' --exclude 'ops/*' --only-show-errors --no-progress"])]
      environment      = [{ name = "AWS_REGION", value = var.region }, { name = "BUCKET", value = var.models_bucket.name }]
      mountPoints      = [{ sourceVolume = "state", containerPath = "/workspace/state" }]
      logConfiguration = local.logs["console"]
    },
    {
      name       = "outputs-sync"
      image      = var.aws_cli_image
      essential  = false
      entryPoint = ["sh", "-c"]
      # registered runs (models/), runs still training on Hyperstack (handover/<run>/live/) and the dataset's
      # reference files (dataset/), every 60 s; the platform's state back to console-state/ (never before it is restored)
      command = [templatefile("${path.module}/templates/outputs_sync.sh", {})]
      environment = [{ name = "AWS_REGION", value = var.region }, { name = "BUCKET", value = var.models_bucket.name },
      { name = "DATA_BUCKET", value = var.data_bucket.name }, { name = "STATE", value = "/workspace/state" }]
      mountPoints = [{ sourceVolume = "outputs", containerPath = "/workspace/outputs" },
        { sourceVolume = "data", containerPath = "/workspace/data" },
      { sourceVolume = "state", containerPath = "/workspace/state", readOnly = true }]
      dependsOn        = [{ containerName = "state-restore", condition = "SUCCESS" }]
      logConfiguration = local.logs["console"]
    },
    {
      name        = "platform"
      image       = local.image["platform"]
      essential   = true
      environment = [for k, v in local.platform_env : { name = k, value = v }]
      secrets = [for k in ["ARGUS_SCORING_TOKEN", "ARGUS_SCORING_ADMIN_TOKEN", "ARGUS_STREAM_CONTROL_KEY"] :
      { name = k, valueFrom = var.app_secret_refs[k] }]
      mountPoints = [
        { sourceVolume = "outputs", containerPath = "/workspace/outputs", readOnly = true },
        { sourceVolume = "data", containerPath = "/workspace/data", readOnly = true },
        { sourceVolume = "state", containerPath = "/workspace/state" },
      ]
      dependsOn        = [{ containerName = "state-restore", condition = "SUCCESS" }]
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
  name                              = "${var.name}-console"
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
    subnets          = var.subnet_ids
    security_groups  = [var.security_group_ids.console]
    assign_public_ip = var.assign_public_ip
  }
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  load_balancer {
    target_group_arn = var.edge.target_group_arns["console"]
    container_name   = "frontend"
    container_port   = 80
  }
  depends_on = [terraform_data.listener_ready, aws_iam_role_policy.task, aws_ecs_cluster_capacity_providers.this]
}

# ---------------------------------------------------------------- MLflow (tracking + registry)
resource "aws_ecs_task_definition" "mlflow" {
  #checkov:skip=CKV_AWS_336:the apps write caches and temporary files (Python, nginx, MLflow); their data lives in volumes and S3
  family                   = "${var.name}-mlflow"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = var.sizes.mlflow.cpu
  memory                   = var.sizes.mlflow.memory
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
      { name = "DB_HOST", value = var.db_host },
      { name = "DB_PORT", value = tostring(var.db_port) },
      { name = "ARTIFACTS", value = "s3://${var.models_bucket.name}/mlflow" },
      { name = "AWS_DEFAULT_REGION", value = var.region },
      # MLflow 3 also starts a background job runner (GenAI jobs; unused here): off, so the task fits sizes.mlflow.memory
      { name = "MLFLOW_SERVER_ENABLE_JOB_EXECUTION", value = "false" },
    ]
    secrets = [{ name = "DB_PASSWORD", valueFrom = var.app_secret_refs["MLFLOW_DB_PASSWORD"] }]
    command = ["sh", "-c", join(" ", [
      "exec mlflow server --host 0.0.0.0 --port 5000 --workers ${var.sizes.mlflow.workers} --static-prefix /mlflow",
      "--backend-store-uri \"postgresql+psycopg2://mlflow:$DB_PASSWORD@$DB_HOST:$DB_PORT/mlflow\"",
      "--artifacts-destination \"$ARTIFACTS\" --serve-artifacts",
    "--allowed-hosts '*' --cors-allowed-origins '${var.edge.console_url}' --x-frame-options NONE"])]
    healthCheck      = local.http_check["mlflow"]
    logConfiguration = local.logs["mlflow"]
  }])
}

resource "aws_ecs_service" "mlflow" {
  name                              = "${var.name}-mlflow"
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
    subnets          = var.subnet_ids
    security_groups  = [var.security_group_ids.mlflow]
    assign_public_ip = var.assign_public_ip
  }
  service_registries { registry_arn = aws_service_discovery_service.this["mlflow"].arn }
  load_balancer {
    target_group_arn = var.edge.target_group_arns["mlflow"]
    container_name   = "mlflow"
    container_port   = 5000
  }
  depends_on = [terraform_data.listener_ready, aws_iam_role_policy.task, aws_ecs_cluster_capacity_providers.this]
}
