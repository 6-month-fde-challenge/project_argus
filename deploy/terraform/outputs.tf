# What `ops.py` and the workflows read (terraform output -json). Sensitive values are only printed when asked for
# (`terraform output -raw handover_key_secret`; ops.py handover-env writes them to .env without echoing them).

# ---------------------------------------------------------------- where to go
output "console_url" {
  description = "The admin console (Cognito sign-in when enable_login; a self-signed certificate warns once without a domain)"
  value       = module.edge.console_url
}
output "mlflow_url" { value = "${module.edge.console_url}/mlflow" }
output "stream_api_docs" { value = "${module.edge.console_url}/live/docs" }
output "cloudwatch_dashboard" {
  value = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards/dashboard/${module.monitoring.dashboard_name}"
}

# ---------------------------------------------------------------- sign-in
output "cognito_user_pool_id" { value = module.edge.cognito.user_pool_id }
output "cognito_client_id" { value = module.edge.cognito.client_id }
output "cognito_domain" { value = module.edge.cognito.domain }
output "cognito_groups" { value = module.edge.cognito.groups }

# ---------------------------------------------------------------- serving
output "gpu_instance_id" { value = module.gpu_host.instance_id }
output "gpu_private_ip" { value = module.gpu_host.private_ip }
output "gpu_instance_type" {
  description = "The GPU AWS placed the host on (the first of gpu_instance_types in stock) and its zone"
  value       = module.gpu_host.instance_type == "" ? "" : "${module.gpu_host.instance_type} in ${module.gpu_host.availability_zone}"
}
output "scoring_url" { value = local.scoring_url }
output "active_run_parameter" { value = module.config.active_run_param.name }
output "code_parameter" { value = module.config.code_param.name }

# ---------------------------------------------------------------- data
output "model_bucket" { value = module.storage.buckets["models"].name }
output "data_bucket" { value = module.storage.buckets["data"].name }
output "audit_bucket" { value = module.storage.buckets["audit"].name }
output "logs_bucket" { value = module.storage.buckets["logs"].name }
output "dataset_function" { value = module.functions.function_names["dataset"] }
output "dataset_database" { value = "${module.database.dataset_database} on ${module.database.identifier}" }
output "protect_data" {
  description = "true: deletion protection on the database, the load balancer and the user pool; buckets kept when not empty"
  value       = var.protect_data
}

# ---------------------------------------------------------------- the training VM's hand-over key
output "handover_key_id" {
  description = "ARGUS_HANDOVER_KEY_ID for the training VM's .env (upload-only to handover/)"
  value       = module.storage.handover_key_id
}
output "handover_key_secret" {
  description = "ARGUS_HANDOVER_KEY_SECRET for the training VM's .env"
  value       = module.storage.handover_key_secret
  sensitive   = true
}

# ---------------------------------------------------------------- everything else ops.py and the console use
output "app_secret_arn" { value = module.config.app_secret_arn }
output "training_secret_arn" { value = module.config.training_secret_arn }
output "ecr_repositories" { value = module.registry.repository_urls }
output "cluster" { value = module.services.cluster_name }
output "services" { value = values(module.services.service_names) }
output "kinesis_streams" { value = module.streaming.stream_names }
output "registrar_function" { value = module.functions.function_names["registrar"] }
output "retrain_function" { value = module.functions.function_names["retrain"] }
output "weekly_report_function" { value = module.functions.function_names["weekly_report"] }
output "alerts_topic_arn" { value = module.notifications.alerts_topic_arn }
output "actions_topic_arn" { value = module.notifications.actions_topic_arn }
output "region" { value = var.region }
