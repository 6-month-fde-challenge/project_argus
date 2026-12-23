variable "name" {
  type = string
}

variable "region" {
  type = string
}

variable "enabled" {
  description = "false = no GPU host (no GPU cost; the stream decides by the fail-open rule)"
  type        = bool
}

variable "instance_types" {
  description = "The GPU instance types in order of preference: the host is the first AWS has in stock"
  type        = list(string)
}

variable "serving" {
  description = "vLLM memory shares and sequence limits (root variable gpu_serving)"
  type = object({
    scorer_gpu_util    = number
    explainer_gpu_util = number
    scorer_max_seqs    = number
    scorer_max_len     = number
    explainer_max_len  = number
  })
}

variable "spot" {
  type = bool
}

variable "ami_id" {
  description = "'' = the latest AWS Deep Learning Base OSS Nvidia Driver GPU AMI (Amazon Linux 2023)"
  type        = string
}

variable "root_gb" {
  type = number
}

variable "vllm_image" {
  type = string
}

variable "serving_config" {
  type = string
}

variable "drift_time" {
  type = string
}

variable "subnet_ids" {
  description = "The subnets (one per availability zone) the host may be placed in, in order of preference"
  type        = list(string)
}

variable "assign_public_ip" {
  type = bool
}

variable "security_group_id" {
  type = string
}

variable "egress_ready" {
  description = "network module: the outbound path exists (the host downloads at boot)"
  type        = list(string)
}

variable "log_retention_days" {
  type = number
}

variable "cw_namespace" {
  description = "Argus/<environment>: the custom metrics (LiveModel, DriftPSI)"
  type        = string
}

variable "models_bucket" {
  type = object({ name = string, arn = string })
}

variable "data_bucket" {
  type = object({ name = string, arn = string })
}

variable "audit_bucket" {
  description = "The audit bucket (name, arn): the audit log's chunks go to scoring-audit/<instance id>/"
  type        = object({ name = string, arn = string })
}

variable "dataset_key" {
  type = string
}

variable "kms_key_arn" {
  type = string
}

variable "app_secret_arn" {
  type = string
}

variable "active_run_param" {
  type = object({ name = string, arn = string })
}

variable "code_param" {
  type = object({ name = string, arn = string })
}

variable "mlflow_url" {
  description = "MLflow inside the VPC (Cloud Map name, with the /mlflow prefix): the host follows the registered model's \"production\" alias ('' = off)"
  type        = string
  default     = ""
}

variable "model_name" {
  description = "The registered model the registrar Lambda versions every run under (MLflow)"
  type        = string
  default     = "argus-fraud"
}
