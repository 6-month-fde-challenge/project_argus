variable "name" {
  type = string
}

variable "account_id" {
  type = string
}

variable "build_dir" {
  description = "Where the zips are written; <build_dir>/dataset is the dataset Lambda's folder (deploy/dataset_bundle.py)"
  type        = string
}

variable "hyperstack_api_file" {
  description = "deploy/hyperstack/hyperstack_api.py: packaged with the retrain Lambda (the same client hs.py uses)"
  type        = string
}

variable "private_subnet_ids" {
  description = "The registrar and the dataset Lambda run here (they reach MLflow and the database)"
  type        = list(string)
}

variable "security_group_ids" {
  description = "network module: lambda (registrar), dataset"
  type        = map(string)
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

variable "dataset_key" {
  type = string
}

variable "alerts_topic_arn" {
  type = string
}

variable "training_secret_arn" {
  type = string
}

variable "active_run_param" {
  type = object({ name = string, arn = string })
}

variable "code_param" {
  type = object({ name = string, arn = string })
}

variable "mlflow_url" {
  description = "MLflow inside the VPC (Cloud Map name), with its /mlflow prefix: where the registrar registers runs"
  type        = string
}

variable "cw_namespace" {
  type = string
}

variable "database" {
  description = "Where the dataset Lambda loads the dataset (database module)"
  type = object({
    address = string, port = number, username = string, admin_database = string, dataset_database = string
  })
}

variable "db_password" {
  description = "The database password (config module), handed to the dataset Lambda encrypted with the stack's KMS key"
  type        = string
  sensitive   = true
}

variable "hyperstack" {
  type = object({
    region = string, flavor = string, flavors = list(string), image = string, environment = string, keypair = string
  })
}

variable "training_max_hours" {
  type = number
}

variable "laptop_vm_grace_hours" {
  type = number
}

variable "retrain_enabled" {
  type = bool
}

variable "retrain_monthly_cron" {
  type = string
}

variable "retrain_quarterly_cron" {
  type = string
}

variable "retrain_profile" {
  type = string
}

variable "weekly_report_enabled" {
  type = bool
}

variable "log_retention_days" {
  type = number
}
