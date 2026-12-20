variable "name" {
  type = string
}

variable "region" {
  type = string
}

variable "image_tag" {
  description = "The git-SHA tag `ops.py plan` pushed to every repository"
  type        = string
}

variable "repository_urls" {
  description = "registry module: stream, platform, frontend, mlflow => repository URL"
  type        = map(string)
}

variable "aws_cli_image" {
  description = "The console's outputs-sync sidecar (pinned public image)"
  type        = string
}

variable "vpc_id" {
  type = string
}

variable "subnet_ids" {
  description = "network module: app_subnet_ids"
  type        = list(string)
}

variable "assign_public_ip" {
  type = bool
}

variable "security_group_ids" {
  description = "network module: role => security group (stream, console, mlflow)"
  type        = map(string)
}

variable "dns_namespace" {
  description = "Cloud Map private DNS: the services find each other as <service>.<namespace>"
  type        = string
}

variable "cw_namespace" {
  type = string
}

variable "log_retention_days" {
  type = number
}

variable "kms_key_arn" {
  type = string
}

variable "models_bucket" {
  type = object({ name = string, arn = string })
}

variable "data_bucket" {
  type = object({ name = string, arn = string })
}

variable "app_secret_arn" {
  type = string
}

variable "app_secret_refs" {
  description = "config module: key => ECS valueFrom"
  type        = map(string)
}

variable "active_run_param" {
  type = object({ name = string, arn = string })
}

variable "kinesis" {
  description = "streaming module: names (transactions, decisions) and ARNs"
  type        = object({ names = map(string), arns = list(string) })
}

variable "actions_topic_arn" {
  type = string
}

variable "edge" {
  description = "edge module: the load balancer, its target groups and listener, the Cognito client, the console URL"
  type = object({
    alb_arn            = string
    console_url        = string
    target_group_arns  = map(string)
    https_listener_arn = string
    cognito            = object({ user_pool_id = string, client_id = string, domain = string, groups = list(string) })
  })
}

variable "enable_login" {
  type = bool
}

variable "functions" {
  description = "functions module: the retrain, dataset and registrar Lambdas the console invokes"
  type        = map(object({ name = string, arn = string }))
}

variable "gpu_host" {
  description = "gpu_host module ('' everywhere without a GPU host)"
  type        = object({ instance_id = string, arn = string, private_ip = string })
}

variable "scoring_url" {
  description = "The Fraud Model API the stream and the console call ('' = none: the fail-open rule decides)"
  type        = string
}

variable "mlflow_url" {
  type = string
}

variable "db_host" {
  description = "database module: MLflow's backend store"
  type        = string
}

variable "db_port" {
  description = "database module: its port (5432 on RDS; taken from the instance, never assumed)"
  type        = number
}

variable "stream" {
  description = "The stream's traffic and scoring-client settings (root variables of the same names)"
  type = object({
    scoring_timeout_s = number, scoring_deadline_ms = number, events_per_sec = number, fraud_rate = number,
    producer_source   = string, batch_size = number
  })
}

variable "sizes" {
  description = "Fargate vCPU units / MiB per service (+ MLflow's web workers)"
  type = object({
    stream  = object({ cpu = number, memory = number })
    console = object({ cpu = number, memory = number })
    mlflow  = object({ cpu = number, memory = number, workers = number })
  })
}

variable "fargate_spot" {
  type = bool
}
