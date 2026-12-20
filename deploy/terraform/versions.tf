# Terraform and provider versions: the exact builds are pinned in .terraform.lock.hcl (committed), so every machine
# and CI plans with the same providers.
terraform {
  required_version = ">= 1.10" # S3-native state locking (use_lockfile)
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.70" }
    random  = { source = "hashicorp/random", version = "~> 3.9" }
    archive = { source = "hashicorp/archive", version = "~> 2.7" }
    tls     = { source = "hashicorp/tls", version = "~> 4.1" }
  }
  # The state: s3://<project>-tfstate-<account>-<region>/<project>/<environment>/terraform.tfstate, encrypted, versioned,
  # locked while a plan or apply runs. deploy/ops.py passes bucket / key / region (the bootstrap stack creates the
  # bucket). The local rehearsal replaces this backend with a local file (deploy/local, never this folder).
  backend "s3" {}
}
