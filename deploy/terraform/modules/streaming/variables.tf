variable "name" {
  type = string
}

variable "region" {
  type = string
}

variable "kinesis_mode" {
  type = string
}

variable "kinesis_shards" {
  type = number
}

variable "audit_bucket_arn" {
  description = "Where Firehose archives the decisions stream (NFR-11)"
  type        = string
}

variable "log_retention_days" {
  type = number
}

variable "kms_key_arn" {
  description = "The stack's key: the audit bucket and the log group are encrypted with it"
  type        = string
}
