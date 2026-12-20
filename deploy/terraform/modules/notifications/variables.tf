variable "name" {
  type = string
}

variable "alert_email" {
  description = "'' = no e-mail subscription"
  type        = string
}

variable "kms_key_arn" {
  description = "The stack's key (the AWS-managed SNS key would not let CloudWatch alarms publish)"
  type        = string
}
