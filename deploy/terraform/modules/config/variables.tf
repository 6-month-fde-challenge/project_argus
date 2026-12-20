variable "name" {
  type = string
}

variable "kms_key_arn" {
  description = "The stack's customer key (storage module)"
  type        = string
}

variable "protect_data" {
  description = "true: a destroyed secret stays restorable for 7 days"
  type        = bool
}
