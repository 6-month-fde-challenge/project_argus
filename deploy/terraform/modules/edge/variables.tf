variable "name" {
  type = string
}

variable "environment" {
  type = string
}

variable "region" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "public_subnet_ids" {
  type = list(string)
}

variable "security_group_id" {
  description = "The load balancer's group (network module): HTTPS from allowed_cidrs"
  type        = string
}

variable "domain_name" {
  type = string
}

variable "certificate_arn" {
  type = string
}

variable "enable_login" {
  type = bool
}

variable "protect_data" {
  description = "true: the load balancer and the user pool refuse a destroy"
  type        = bool
}

variable "access_logs_bucket" {
  description = "The logs bucket (storage module): access logs under alb/"
  type        = string
}

variable "access_logs_bucket_ready" {
  description = "storage module: the logs bucket's policy (exists once the load balancer may write)"
  type        = string
}

variable "waf_enabled" {
  description = "A WAF with AWS managed rules and a per-IP rate limit in front of the load balancer (~USD 8/month)"
  type        = bool
}

variable "waf_rate_limit" {
  description = "Requests per 5 minutes from one IP before it is blocked for a while"
  type        = number
}

variable "kms_key_arn" {
  description = "The stack's key: the WAF log group is encrypted with it"
  type        = string
}

variable "log_retention_days" {
  type = number
}
