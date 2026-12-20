variable "name" {
  description = "<project>-<environment>: the prefix of every name"
  type        = string
}

variable "region" {
  type = string
}

variable "vpc_cidr" {
  type = string
}

variable "nat_mode" {
  description = "none | instance | gateway (see the root variable)"
  type        = string
}

variable "allowed_cidrs" {
  description = "Who may reach the load balancer"
  type        = list(string)
}

variable "log_retention_days" {
  type = number
}

variable "kms_key_arn" {
  description = "The stack's key: the flow-log group is encrypted with it"
  type        = string
}
