# Secrets Manager (KMS customer key; deleted at once on destroy: recovery_window_in_days = 0, so a new `up` with the
# same names works right away). Two secrets, one JSON document each (ECS injects single keys: <arn>:<KEY>::).
#   <name>/app       generated here: ARGUS_SCORING_TOKEN, ARGUS_SCORING_ADMIN_TOKEN, ARGUS_STREAM_CONTROL_KEY,
#                    MLFLOW_DB_PASSWORD, REDIS_PASSWORD (the GPU host's feature store). Never in an image, a log or git.
#   <name>/training  written by `python deploy/ops.py secrets` from your .env (SUPABASE_URL, SUPABASE_KEY, HF_TOKEN,
#                    HYPERSTACK_API_KEY) plus the hand-over key: what a scheduled training VM needs. Terraform creates it
#                    empty and never overwrites it (its values are not in the Terraform state).

resource "random_password" "app" {
  for_each = toset(["ARGUS_SCORING_TOKEN", "ARGUS_SCORING_ADMIN_TOKEN", "ARGUS_STREAM_CONTROL_KEY", "MLFLOW_DB_PASSWORD", "REDIS_PASSWORD"])
  length   = 40
  special  = false # safe in URLs, headers and .env files
}

resource "aws_secretsmanager_secret" "app" {
  name                    = "${local.name}/app"
  kms_key_id              = aws_kms_key.this.arn
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id     = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({ for k, p in random_password.app : k => p.result })
}

resource "aws_secretsmanager_secret" "training" {
  name                    = "${local.name}/training"
  kms_key_id              = aws_kms_key.this.arn
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "training" {
  secret_id     = aws_secretsmanager_secret.training.id
  secret_string = jsonencode({})
  lifecycle { ignore_changes = [secret_string] } # ops.py secrets owns the values
}

locals {
  app_secret = aws_secretsmanager_secret.app.arn
  # ECS "valueFrom" for one key of the app secret
  app_key = { for k in keys(random_password.app) : k => "${aws_secretsmanager_secret.app.arn}:${k}::" }
}
