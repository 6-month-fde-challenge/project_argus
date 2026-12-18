# Lambda functions (python 3.13, code in lambda/):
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
  source_file = "${path.module}/lambda/registrar.py"
  output_path = "${path.module}/.build/registrar.zip"
}

data "archive_file" "retrain" {
  type        = "zip"
  output_path = "${path.module}/.build/retrain.zip"
  source {
    content  = file("${path.module}/lambda/retrain.py")
    filename = "retrain.py"
  }
  source {
    content  = file("${path.module}/../hyperstack/hyperstack_api.py")
    filename = "hyperstack_api.py"
  }
}

data "archive_file" "weekly_report" {
  type        = "zip"
  source_file = "${path.module}/lambda/weekly_report.py"
  output_path = "${path.module}/.build/weekly_report.zip"
}

locals {
  lambdas = {
    registrar = {
      zip = data.archive_file.registrar, handler = "registrar.handler", timeout = 900, memory = 1769
      env = {
        MODEL_BUCKET      = aws_s3_bucket.this["models"].bucket, MLFLOW_URL = local.mlflow_url,
        MLFLOW_MODEL_NAME = "argus-fraud", ALERTS_TOPIC = aws_sns_topic.alerts.arn
      }
      policy = [
        { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.this["models"].arn },
        { Effect = "Allow", Action = ["s3:GetObject", "s3:DeleteObject"], Resource = "${aws_s3_bucket.this["models"].arn}/handover/*" },
        { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${aws_s3_bucket.this["models"].arn}/models/*" },
        { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = aws_kms_key.this.arn },
        { Effect = "Allow", Action = ["sns:Publish"], Resource = aws_sns_topic.alerts.arn },
      ]
    }
    retrain = {
      zip = data.archive_file.retrain, handler = "retrain.handler", timeout = 120, memory = 256
      env = {
        MODEL_BUCKET       = aws_s3_bucket.this["models"].bucket, TRAINING_SECRET = aws_secretsmanager_secret.training.arn,
        CODE_PARAM         = aws_ssm_parameter.serving_code.name, TRAINING_MAX_HOURS = tostring(var.training_max_hours),
        ALERTS_TOPIC       = aws_sns_topic.alerts.arn, HYPERSTACK = jsonencode(var.hyperstack),
        LAPTOP_GRACE_HOURS = tostring(var.laptop_vm_grace_hours)
      }
      policy = [
        { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.training.arn },
        { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = aws_ssm_parameter.serving_code.arn },
        { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.this["models"].arn },
        { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.this["models"].arn}/*" },
        { Effect = "Allow", Action = ["s3:ListBucketVersions"], Resource = aws_s3_bucket.this["models"].arn },
        { Effect = "Allow", Action = ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"], Resource = "${aws_s3_bucket.this["models"].arn}/retrain/*" },
        { Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = aws_kms_key.this.arn },
        { Effect = "Allow", Action = ["sns:Publish"], Resource = aws_sns_topic.alerts.arn },
      ]
    }
    weekly_report = {
      zip = data.archive_file.weekly_report, handler = "weekly_report.handler", timeout = 120, memory = 256
      env = {
        MODEL_BUCKET     = aws_s3_bucket.this["models"].bucket, CW_NAMESPACE = local.cw_namespace,
        ACTIVE_RUN_PARAM = local.ssm_active, ALERTS_TOPIC = aws_sns_topic.alerts.arn, ALARM_PREFIX = local.name
      }
      policy = [
        { Effect = "Allow", Action = ["cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms"], Resource = "*" },
        { Effect = "Allow", Action = ["ssm:GetParameter"], Resource = aws_ssm_parameter.active_run.arn },
        { Effect = "Allow", Action = ["s3:PutObject"], Resource = "${aws_s3_bucket.this["models"].arn}/reports/*" },
        { Effect = "Allow", Action = ["kms:GenerateDataKey"], Resource = aws_kms_key.this.arn },
        { Effect = "Allow", Action = ["sns:Publish"], Resource = aws_sns_topic.alerts.arn },
      ]
    }
  }
}

resource "aws_iam_role" "lambda" {
  for_each           = local.lambdas
  name               = "${local.name}-${replace(each.key, "_", "-")}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy" "lambda" {
  for_each = local.lambdas
  name     = "${local.name}-${replace(each.key, "_", "-")}"
  role     = aws_iam_role.lambda[each.key].id
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(each.value.policy, [
    { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.lambda[each.key].arn}:*" },
  ]) })
}

resource "aws_iam_role_policy_attachment" "registrar_vpc" {
  role       = aws_iam_role.lambda["registrar"].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_cloudwatch_log_group" "lambda" {
  for_each          = local.lambdas
  name              = "/aws/lambda/${local.name}-${replace(each.key, "_", "-")}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "registrar" {
  function_name    = "${local.name}-registrar"
  role             = aws_iam_role.lambda["registrar"].arn
  runtime          = "python3.13"
  handler          = local.lambdas.registrar.handler
  filename         = local.lambdas.registrar.zip.output_path
  source_code_hash = local.lambdas.registrar.zip.output_base64sha256
  timeout          = local.lambdas.registrar.timeout
  memory_size      = local.lambdas.registrar.memory
  environment { variables = local.lambdas.registrar.env }
  vpc_config {
    subnet_ids         = aws_subnet.private[*].id
    security_group_ids = [aws_security_group.lambda.id]
  }
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda["registrar"].name
  }
  depends_on = [aws_iam_role_policy.lambda, aws_iam_role_policy_attachment.registrar_vpc]
}

resource "aws_lambda_function" "retrain" {
  function_name    = "${local.name}-retrain"
  role             = aws_iam_role.lambda["retrain"].arn
  runtime          = "python3.13"
  handler          = local.lambdas.retrain.handler
  filename         = local.lambdas.retrain.zip.output_path
  source_code_hash = local.lambdas.retrain.zip.output_base64sha256
  timeout          = local.lambdas.retrain.timeout
  memory_size      = local.lambdas.retrain.memory
  environment { variables = local.lambdas.retrain.env }
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda["retrain"].name
  }
  depends_on = [aws_iam_role_policy.lambda]
}

resource "aws_lambda_function" "weekly_report" {
  function_name    = "${local.name}-weekly-report"
  role             = aws_iam_role.lambda["weekly_report"].arn
  runtime          = "python3.13"
  handler          = local.lambdas.weekly_report.handler
  filename         = local.lambdas.weekly_report.zip.output_path
  source_code_hash = local.lambdas.weekly_report.zip.output_base64sha256
  timeout          = local.lambdas.weekly_report.timeout
  memory_size      = local.lambdas.weekly_report.memory
  environment { variables = local.lambdas.weekly_report.env }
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
  source_arn     = aws_s3_bucket.this["models"].arn
  source_account = local.account
}

resource "aws_s3_bucket_notification" "handover" {
  bucket = aws_s3_bucket.this["models"].id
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
  for_each = local.schedules
  name     = "${local.name}-${each.key}"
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
