# Lambda functions (python 3.13, code in src/):
#   registrar      S3 event on handover/<run>/bundle.json: verify every file's sha256, copy to models/<run>/, register
#                  the run in MLflow (REST, through the VPC), SNS. In the private subnets (reaches MLflow by Cloud Map name).
#   retrain        start / status / stop / reap Hyperstack training VMs (Hyperstack API key from Secrets Manager).
#                  The console invokes it; monthly + quarterly schedules (off by default: retrain_enabled); the reaper
#                  schedule (every 30 min, always on: an orphaned VM costs ~$1.4/h) deletes finished or overrun VMs,
#                  and VMs started from an operator's machine (argus-laptop-*) once their run is safe in S3 and that
#                  machine did not delete them within laptop_vm_grace_hours.
#   weekly-report  MLOPS-03: weekly CloudWatch summary -> s3://<model bucket>/reports/weekly/ + e-mail.

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "archive_file" "registrar" {
  type        = "zip"
  source_file = "${path.module}/src/registrar.py"
  output_path = "${var.build_dir}/registrar.zip"
}

data "archive_file" "retrain" {
  type        = "zip"
  output_path = "${var.build_dir}/retrain.zip"
  source {
    content  = file("${path.module}/src/retrain.py")
    filename = "retrain.py"
  }
  source {
    content  = file(var.hyperstack_api_file)
    filename = "hyperstack_api.py"
  }
}

# the dataset Lambda: its handler, argus_sample_data/ingest.py + sql/ and the pinned PostgreSQL driver, assembled by
# deploy/dataset_bundle.py into <build_dir>/dataset (ops.py, the local rehearsal and CI build it before any plan)
data "archive_file" "dataset" {
  type        = "zip"
  source_dir  = "${var.build_dir}/dataset"
  output_path = "${var.build_dir}/dataset.zip"
}

data "archive_file" "weekly_report" {
  type        = "zip"
  source_file = "${path.module}/src/weekly_report.py"
  output_path = "${var.build_dir}/weekly_report.zip"
}

locals {
  lambdas = {
    registrar = {
      zip = data.archive_file.registrar, handler = "registrar.handler", timeout = 900, memory = 1769
      env = {
        MODEL_BUCKET      = var.models_bucket.name, MLFLOW_URL = var.mlflow_url,
        MLFLOW_MODEL_NAME = "argus-fraud", ALERTS_TOPIC = var.alerts_topic_arn
      }
      policy = [
        { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.models_bucket.arn },
        { Effect = "Allow", Action = ["s3:GetObject", "s3:DeleteObject"], Resource = "${var.models_bucket.arn}/handover/*" },
        { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${var.models_bucket.arn}/models/*" },
        { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = var.kms_key_arn },
        { Effect = "Allow", Action = ["sns:Publish"], Resource = var.alerts_topic_arn },
      ]
    }
    retrain = {
      zip = data.archive_file.retrain, handler = "retrain.handler", timeout = 120, memory = 256
      env = {
        MODEL_BUCKET       = var.models_bucket.name, TRAINING_SECRET = var.training_secret_arn,
        CODE_PARAM         = var.code_param.name, TRAINING_MAX_HOURS = tostring(var.training_max_hours),
        ALERTS_TOPIC       = var.alerts_topic_arn, HYPERSTACK = jsonencode(var.hyperstack),
        LAPTOP_GRACE_HOURS = tostring(var.laptop_vm_grace_hours), DATA_BUCKET = var.data_bucket.name
        DATASET_KEY        = var.dataset_key
      }
      policy = [
        { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = var.training_secret_arn },
        { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = var.code_param.arn },
        { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.models_bucket.arn },
        { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.models_bucket.arn}/*" },
        { Effect = "Allow", Action = ["s3:ListBucketVersions"], Resource = var.models_bucket.arn },
        { Effect = "Allow", Action = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"], Resource = "${var.models_bucket.arn}/retrain/*" },
        # the dataset archive a VM downloads (presigned: the URL carries this role's read)
        { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.data_bucket.arn },
        { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.data_bucket.arn}/dataset/*" },
        { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = var.kms_key_arn },
        { Effect = "Allow", Action = ["sns:Publish"], Resource = var.alerts_topic_arn },
      ]
    }
    # loads the dataset (S3) into the database argus_data on the RDS instance and reports on it (inside the VPC: the
    # database is private). The password reaches it as an environment variable encrypted with the stack's KMS key:
    # the private subnets have no route to Secrets Manager (that would take one more interface endpoint, ~USD 7/month).
    dataset = {
      zip = data.archive_file.dataset, handler = "dataset.handler", timeout = 900, memory = 1024
      env = {
        DATA_BUCKET       = var.data_bucket.name
        DB_HOST           = var.database.address
        DB_PORT           = tostring(var.database.port)
        DB_USER           = var.database.username
        DB_PASSWORD       = var.db_password
        DB_NAME           = var.database.dataset_database
        DB_ADMIN_DATABASE = var.database.admin_database
        DB_SSLMODE        = "require"
      }
      policy = [
        { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.data_bucket.arn },
        { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.data_bucket.arn}/dataset/*" },
        { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn },
      ]
    }
    weekly_report = {
      zip = data.archive_file.weekly_report, handler = "weekly_report.handler", timeout = 120, memory = 256
      env = {
        MODEL_BUCKET     = var.models_bucket.name, CW_NAMESPACE = var.cw_namespace,
        ACTIVE_RUN_PARAM = var.active_run_param.name, ALERTS_TOPIC = var.alerts_topic_arn, ALARM_PREFIX = var.name
      }
      policy = [
        { Effect = "Allow", Action = ["cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms"], Resource = "*" },
        { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = var.active_run_param.arn },
        { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${var.models_bucket.arn}/reports/*" },
        { Effect = "Allow", Action = ["kms:GenerateDataKey"], Resource = var.kms_key_arn },
        { Effect = "Allow", Action = ["sns:Publish"], Resource = var.alerts_topic_arn },
      ]
    }
  }
}

resource "aws_iam_role" "lambda" {
  for_each           = local.lambdas
  name               = "${var.name}-${replace(each.key, "_", "-")}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy" "lambda" {
  #checkov:skip=CKV_AWS_355:only X-Ray and CloudWatch metric reads use "*": those actions have no resource-level permissions
  #checkov:skip=CKV_AWS_290:X-Ray and CloudWatch metric reads cannot be scoped to a resource
  for_each = local.lambdas
  name     = "${var.name}-${replace(each.key, "_", "-")}"
  role     = aws_iam_role.lambda[each.key].id
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(each.value.policy, [
    { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.lambda[each.key].arn}:*" },
    { Effect = "Allow", Action = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"], Resource = "*" }, # tracing (no resource-level permissions)
    { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = var.kms_key_arn },    # its environment, the alerts topic
    { Effect = "Allow", Action = ["sns:Publish"], Resource = var.alerts_topic_arn },                      # a failed event
  ]) })
}

resource "aws_iam_role_policy_attachment" "registrar_vpc" {
  role       = aws_iam_role.lambda["registrar"].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_iam_role_policy_attachment" "dataset_vpc" {
  role       = aws_iam_role.lambda["dataset"].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_cloudwatch_log_group" "lambda" {
  #checkov:skip=CKV_AWS_338:retention is log_retention_days per environment (cost)
  for_each          = local.lambdas
  name              = "/aws/lambda/${var.name}-${replace(each.key, "_", "-")}"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}

resource "aws_lambda_function" "registrar" {
  #checkov:skip=CKV_AWS_115:reserved concurrency would take from the account's pool (new accounts have 10); one ingest at a time is enforced by a database lock
  #checkov:skip=CKV_AWS_272:the code is built from the reviewed repository by the pipeline that deploys it; no separate signing profile
  function_name    = "${var.name}-registrar"
  role             = aws_iam_role.lambda["registrar"].arn
  runtime          = "python3.13"
  handler          = local.lambdas.registrar.handler
  filename         = local.lambdas.registrar.zip.output_path
  source_code_hash = local.lambdas.registrar.zip.output_base64sha256
  timeout          = local.lambdas.registrar.timeout
  memory_size      = local.lambdas.registrar.memory
  kms_key_arn      = var.kms_key_arn
  dead_letter_config { target_arn = var.alerts_topic_arn } # a failed asynchronous event becomes an alert
  environment { variables = local.lambdas.registrar.env }
  vpc_config {
    subnet_ids         = var.private_subnet_ids
    security_group_ids = [var.security_group_ids.lambda]
  }
  tracing_config { mode = "Active" }
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda["registrar"].name
  }
  depends_on = [aws_iam_role_policy.lambda, aws_iam_role_policy_attachment.registrar_vpc]
}

resource "aws_lambda_function" "retrain" {
  #checkov:skip=CKV_AWS_115:reserved concurrency would take from the account's pool (new accounts have 10); one ingest at a time is enforced by a database lock
  #checkov:skip=CKV_AWS_272:the code is built from the reviewed repository by the pipeline that deploys it; no separate signing profile
  #checkov:skip=CKV_AWS_117:calls APIs outside the VPC (Hyperstack, CloudWatch, SNS) and touches no private resource; the VPC has no NAT by default
  function_name    = "${var.name}-retrain"
  role             = aws_iam_role.lambda["retrain"].arn
  runtime          = "python3.13"
  handler          = local.lambdas.retrain.handler
  filename         = local.lambdas.retrain.zip.output_path
  source_code_hash = local.lambdas.retrain.zip.output_base64sha256
  timeout          = local.lambdas.retrain.timeout
  memory_size      = local.lambdas.retrain.memory
  kms_key_arn      = var.kms_key_arn
  dead_letter_config { target_arn = var.alerts_topic_arn } # a failed asynchronous event becomes an alert
  environment { variables = local.lambdas.retrain.env }
  tracing_config { mode = "Active" }
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda["retrain"].name
  }
  depends_on = [aws_iam_role_policy.lambda]
}

resource "aws_lambda_function" "dataset" {
  #checkov:skip=CKV_AWS_115:reserved concurrency would take from the account's pool (new accounts have 10); one ingest at a time is enforced by a database lock
  #checkov:skip=CKV_AWS_272:the code is built from the reviewed repository by the pipeline that deploys it; no separate signing profile
  function_name    = "${var.name}-dataset"
  role             = aws_iam_role.lambda["dataset"].arn
  runtime          = "python3.13"
  handler          = local.lambdas.dataset.handler
  filename         = local.lambdas.dataset.zip.output_path
  source_code_hash = local.lambdas.dataset.zip.output_base64sha256
  timeout          = local.lambdas.dataset.timeout
  memory_size      = local.lambdas.dataset.memory
  kms_key_arn      = var.kms_key_arn
  dead_letter_config { target_arn = var.alerts_topic_arn } # a failed asynchronous event becomes an alert
  environment { variables = local.lambdas.dataset.env }
  vpc_config {
    subnet_ids         = var.private_subnet_ids
    security_group_ids = [var.security_group_ids.dataset]
  }
  tracing_config { mode = "Active" }
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda["dataset"].name
  }
  depends_on = [aws_iam_role_policy.lambda, aws_iam_role_policy_attachment.dataset_vpc]
}

resource "aws_lambda_function" "weekly_report" {
  #checkov:skip=CKV_AWS_115:reserved concurrency would take from the account's pool (new accounts have 10); one ingest at a time is enforced by a database lock
  #checkov:skip=CKV_AWS_272:the code is built from the reviewed repository by the pipeline that deploys it; no separate signing profile
  #checkov:skip=CKV_AWS_117:calls APIs outside the VPC (Hyperstack, CloudWatch, SNS) and touches no private resource; the VPC has no NAT by default
  function_name    = "${var.name}-weekly-report"
  role             = aws_iam_role.lambda["weekly_report"].arn
  runtime          = "python3.13"
  handler          = local.lambdas.weekly_report.handler
  filename         = local.lambdas.weekly_report.zip.output_path
  source_code_hash = local.lambdas.weekly_report.zip.output_base64sha256
  timeout          = local.lambdas.weekly_report.timeout
  memory_size      = local.lambdas.weekly_report.memory
  kms_key_arn      = var.kms_key_arn
  dead_letter_config { target_arn = var.alerts_topic_arn } # a failed asynchronous event becomes an alert
  environment { variables = local.lambdas.weekly_report.env }
  tracing_config { mode = "Active" }
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda["weekly_report"].name
  }
  depends_on = [aws_iam_role_policy.lambda]
}

# ---------------------------------------------------------------- hand-over -> registrar
resource "aws_lambda_permission" "registrar_s3" {
  statement_id   = "s3-handover"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.registrar.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = var.models_bucket.arn
  source_account = var.account_id
}

resource "aws_s3_bucket_notification" "handover" {
  bucket = var.models_bucket.name
  lambda_function {
    lambda_function_arn = aws_lambda_function.registrar.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "handover/"
    filter_suffix       = "/bundle.json"
  }
  depends_on = [aws_lambda_permission.registrar_s3]
}

resource "aws_lambda_function_event_invoke_config" "registrar" {
  function_name                = aws_lambda_function.registrar.function_name
  maximum_retry_attempts       = 2 # a retry resumes: files already copied (same sha256) are skipped
  maximum_event_age_in_seconds = 21600
}

# ---------------------------------------------------------------- schedules
locals {
  schedules = merge(
    {
      retrain-reaper = { expr = "rate(30 minutes)", fn = aws_lambda_function.retrain.arn, on = true,
      input = { action = "reap" } }
      weekly-report = { expr = "cron(30 3 ? * MON *)", fn = aws_lambda_function.weekly_report.arn, on = var.weekly_report_enabled,
      input = {} }
    },
    {
      retrain-monthly = { expr = var.retrain_monthly_cron, fn = aws_lambda_function.retrain.arn, on = var.retrain_enabled,
        input = { action = "start", profile = var.retrain_profile, run_name = "argus_{yyyymm}", requested_by = "schedule",
      approved_by = "schedule", reason = "monthly refresh" } }
      retrain-quarterly = { expr = var.retrain_quarterly_cron, fn = aws_lambda_function.retrain.arn, on = var.retrain_enabled,
        input = { action = "start", profile = var.retrain_profile, run_name = "argus_{yyyymm}_q", requested_by = "schedule",
      approved_by = "schedule", reason = "quarterly full retrain" } }
    },
  )
}

resource "aws_scheduler_schedule" "this" {
  #checkov:skip=CKV_AWS_297:a schedule's input is an action name and a run-name pattern, nothing confidential
  for_each = local.schedules
  name     = "${var.name}-${each.key}"
  state    = each.value.on ? "ENABLED" : "DISABLED"
  flexible_time_window { mode = "OFF" }
  schedule_expression          = each.value.expr
  schedule_expression_timezone = "UTC"
  target {
    arn      = each.value.fn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode(each.value.input)
    retry_policy { maximum_retry_attempts = 0 }
  }
}

# ---------------------------------------------------------------- the role EventBridge Scheduler invokes them with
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
  name               = "${var.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

resource "aws_iam_role_policy" "scheduler" {
  name = "${var.name}-scheduler"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = [aws_lambda_function.retrain.arn, aws_lambda_function.weekly_report.arn] },
  ] })
}
