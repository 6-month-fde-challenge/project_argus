# The stack's configuration: Secrets Manager (encrypted with the stack's KMS key) and two SSM parameters.
# Secrets: one JSON document each (ECS injects single keys: <arn>:<KEY>::). Never in an image, a log or git.
#   <name>/app       generated here: ARGUS_SCORING_TOKEN, ARGUS_SCORING_ADMIN_TOKEN, ARGUS_STREAM_CONTROL_KEY,
#                    MLFLOW_DB_PASSWORD, REDIS_PASSWORD (the GPU host's feature store)
#   <name>/training  written by `python deploy/ops.py secrets` from your .env (HYPERSTACK_API_KEY, optional HF_TOKEN)
#                    plus the hand-over key: what a scheduled training VM needs. Terraform creates it empty and never
#                    overwrites it (its values are not in the state).
# Deleted at once on destroy (recovery_window_in_days = 0, so a new `up` with the same names works right away);
# with protect_data AWS keeps them 7 days, restorable.
# Parameters:
#   /<name>/active-run  which run the GPU host serves ("none" until one is activated; the console and ops.py serve
#                       write it, Terraform never overwrites it)
#   /<name>/code        the serving code tarball s3://<models>/code/argus-<tag>.tar.gz (ops.py writes it after each
#                       deploy): the GPU host rebuilds the Fraud Model API when it changes, a training VM downloads it

locals {
  recovery_days = var.protect_data ? 7 : 0
}

resource "random_password" "app" {
  for_each = toset(["ARGUS_SCORING_TOKEN", "ARGUS_SCORING_ADMIN_TOKEN", "ARGUS_STREAM_CONTROL_KEY", "MLFLOW_DB_PASSWORD", "REDIS_PASSWORD"])
  length   = 40
  special  = false # safe in URLs, headers and .env files
}

resource "aws_secretsmanager_secret" "app" {
  #checkov:skip=CKV2_AWS_57:the generated tokens rotate with `terraform apply -replace=module.config.random_password.app[...]`, which also updates every reader
  name                    = "${var.name}/app"
  kms_key_id              = var.kms_key_arn
  recovery_window_in_days = local.recovery_days
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id     = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({ for k, p in random_password.app : k => p.result })
}

resource "aws_secretsmanager_secret" "training" {
  #checkov:skip=CKV2_AWS_57:holds the operator's third-party keys (Hyperstack, Hugging Face): rotated at their source, then `ops.py secrets`
  name                    = "${var.name}/training"
  kms_key_id              = var.kms_key_arn
  recovery_window_in_days = local.recovery_days
}

resource "aws_secretsmanager_secret_version" "training" {
  secret_id     = aws_secretsmanager_secret.training.id
  secret_string = jsonencode({})
  lifecycle { ignore_changes = [secret_string] } # ops.py secrets owns the values
}

resource "aws_ssm_parameter" "active_run" {
  #checkov:skip=CKV2_AWS_34:a run name, not a secret
  name  = "/${var.name}/active-run"
  type  = "String"
  value = "none"
  lifecycle { ignore_changes = [value] }
}

resource "aws_ssm_parameter" "serving_code" {
  #checkov:skip=CKV2_AWS_34:an S3 key, not a secret
  name  = "/${var.name}/code"
  type  = "String"
  value = "none"
  lifecycle { ignore_changes = [value] } # ops.py deploy owns the value
}
