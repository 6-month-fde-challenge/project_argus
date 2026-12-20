variable "name" {
  type = string
}

variable "subnet_ids" {
  description = "The private subnets"
  type        = list(string)
}

variable "security_group_id" {
  type = string
}

variable "instance_class" {
  type = string
}

variable "multi_az" {
  description = "A standby in the second AZ (twice the cost; production with protect_data)"
  type        = bool
}

variable "password" {
  type      = string
  sensitive = true
}

variable "protect_data" {
  type = bool
}
