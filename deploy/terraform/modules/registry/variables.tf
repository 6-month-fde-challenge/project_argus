variable "name" {
  type = string
}

variable "repositories" {
  description = "The images ECS runs (scoring and training are built on the GPU host / training VM from the code tarball)"
  type        = list(string)
}

variable "protect_data" {
  type = bool
}
