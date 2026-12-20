provider "aws" {
  region = var.region
  # every resource is tagged: `ops.py audit` finds anything of the project, and cost reports split by environment
  default_tags {
    tags = { Project = var.project, Environment = var.environment, ManagedBy = "terraform" }
  }
}
