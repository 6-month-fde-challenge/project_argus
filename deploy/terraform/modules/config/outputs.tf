output "app_secret_arn" { value = aws_secretsmanager_secret.app.arn }
output "training_secret_arn" { value = aws_secretsmanager_secret.training.arn }

output "app_secret_refs" {
  description = "key => ECS valueFrom of one key of the app secret (<arn>:<KEY>::)"
  value       = { for k in keys(random_password.app) : k => "${aws_secretsmanager_secret.app.arn}:${k}::" }
}

output "db_password" {
  description = "MLFLOW_DB_PASSWORD: the database's master password (the database module, the dataset Lambda)"
  value       = random_password.app["MLFLOW_DB_PASSWORD"].result
  sensitive   = true
}

output "active_run_param" { value = { name = aws_ssm_parameter.active_run.name, arn = aws_ssm_parameter.active_run.arn } }
output "code_param" { value = { name = aws_ssm_parameter.serving_code.name, arn = aws_ssm_parameter.serving_code.arn } }
