# ARGUS on AWS (ap-south-1), Plan D: everything that serves payments runs here; Hyperstack only trains.
# See deploy/README.md. `python deploy/ops.py up` applies it; `python deploy/ops.py down --all` removes ALL of it.
terraform {
  required_version = ">= 1.10" # S3-native state locking (use_lockfile)
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.70" }
    random  = { source = "hashicorp/random", version = "~> 3.9" }
    archive = { source = "hashicorp/archive", version = "~> 2.7" }
    tls     = { source = "hashicorp/tls", version = "~> 4.1" }
  }
  # bucket / key / region come from deploy/ops.py (the state bucket is created by deploy/terraform/bootstrap)
  backend "s3" {}
}

provider "aws" {
  region = var.region
  default_tags { tags = local.tags } # every resource is tagged Project=<project>: `ops.py audit` finds them all
}
