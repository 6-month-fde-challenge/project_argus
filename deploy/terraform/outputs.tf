# What `ops.py` and the workflows read (terraform output -json). Sensitive values are only printed when asked for
# (`terraform output -raw handover_key_secret`; ops.py handover-env writes them to .env without echoing them).

output "console_url" {
  description = "The admin console (Cognito sign-in when enable_login; a self-signed certificate warns once without a domain)"
  value       = local.console_url
}
output "mlflow_url" { value = "${local.console_url}/mlflow" }
output "stream_api_docs" { value = "${local.console_url}/live/docs" }
output "cloudwatch_dashboard" {
  value = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards/dashboard/${local.name}"
}

output "cognito_user_pool_id" { value = aws_cognito_user_pool.this.id }
output "cognito_client_id" { value = aws_cognito_user_pool_client.alb.id }
output "cognito_domain" { value = "${aws_cognito_user_pool_domain.this.domain}.auth.${var.region}.amazoncognito.com" }
output "cognito_groups" { value = sort([for g in aws_cognito_user_group.this : g.name]) }

output "gpu_instance_id" { value = var.gpu_host_enabled ? aws_instance.gpu[0].id : "" }
output "gpu_private_ip" { value = local.gpu_ip }
output "scoring_url" { value = local.scoring_url }
output "active_run_parameter" { value = aws_ssm_parameter.active_run.name }
output "code_parameter" { value = aws_ssm_parameter.serving_code.name }

output "model_bucket" { value = aws_s3_bucket.this["models"].bucket }
output "data_bucket" { value = aws_s3_bucket.this["data"].bucket }
output "audit_bucket" { value = aws_s3_bucket.this["audit"].bucket }
output "logs_bucket" { value = aws_s3_bucket.this["logs"].bucket }
output "handover_key_id" {
  description = "ARGUS_HANDOVER_KEY_ID for the training VM's .env (upload-only to handover/)"
  value       = aws_iam_access_key.handover.id
}
output "handover_key_secret" {
  description = "ARGUS_HANDOVER_KEY_SECRET for the training VM's .env"
  value       = aws_iam_access_key.handover.secret
  sensitive   = true
}

output "app_secret_arn" { value = aws_secretsmanager_secret.app.arn }
output "training_secret_arn" { value = aws_secretsmanager_secret.training.arn }
output "ecr_repositories" { value = { for k, r in aws_ecr_repository.this : k => r.repository_url } }
output "cluster" { value = aws_ecs_cluster.this.name }
output "services" { value = [aws_ecs_service.stream.name, aws_ecs_service.console.name, aws_ecs_service.mlflow.name] }
output "kinesis_streams" { value = { for k, s in aws_kinesis_stream.this : k => s.name } }
output "registrar_function" { value = aws_lambda_function.registrar.function_name }
output "retrain_function" { value = aws_lambda_function.retrain.function_name }
output "weekly_report_function" { value = aws_lambda_function.weekly_report.function_name }
output "alerts_topic_arn" { value = aws_sns_topic.alerts.arn }
output "actions_topic_arn" { value = aws_sns_topic.actions.arn }
output "region" { value = var.region }
