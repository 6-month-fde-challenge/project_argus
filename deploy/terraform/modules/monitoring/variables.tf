variable "name" {
  type = string
}

variable "environment" {
  type = string
}

variable "region" {
  type = string
}

variable "cw_namespace" {
  type = string
}

variable "alerts_topic_arn" {
  description = "Every alarm notifies here, when it fires and when it clears"
  type        = string
}

variable "latency_p99_ms" {
  type = number
}

variable "alb_arn_suffix" {
  type = string
}

variable "target_group_arn_suffixes" {
  type = map(string)
}

variable "cluster_name" {
  type = string
}

variable "service_names" {
  description = "stream, console, mlflow => ECS service name"
  type        = map(string)
}

variable "transactions_stream" {
  type = string
}

variable "firehose_name" {
  type = string
}

variable "gpu_instance_id" {
  description = "The GPU host's instance id ('' without one)"
  type        = string
}

variable "log_group_names" {
  description = "stream, console, gpu_host => log group (the dashboard's error table)"
  type        = object({ stream = string, console = string, gpu_host = string })
}

variable "scoring_url" {
  type = string
}

variable "console_url" {
  type = string
}

variable "gpu_host_enabled" {
  description = "Known at plan time (the instance id is not): whether the GPU alarms exist"
  type        = bool
}
