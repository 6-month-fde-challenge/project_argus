variable "name" {
  type = string
}

variable "account_id" {
  description = "Bucket names end with the account id: globally unique, and never another account's bucket"
  type        = string
}

variable "protect_data" {
  description = "true: the buckets refuse a destroy while they hold data; the KMS key waits 30 days before deletion"
  type        = bool
}

variable "audit_lock_mode" {
  type = string
}

variable "audit_lock_days" {
  type = number
}

variable "audit_retention_days" {
  type = number
}

variable "region" {
  description = "The key policy lets CloudWatch Logs of this region encrypt the log groups"
  type        = string
}
