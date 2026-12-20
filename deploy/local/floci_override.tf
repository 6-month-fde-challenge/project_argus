# Rehearsal only (deploy/local/rehearse.py copies this next to a COPY of deploy/terraform, inside a Docker volume):
# the same stack, applied to Floci (an AWS emulator in a container) with local state. Never used against AWS; the real
# Terraform files stay untouched and nothing is written into the repository.
terraform {
  backend "local" {
    path = "/work/state/terraform.tfstate"
  }
}

provider "aws" {
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
  skip_region_validation      = true
  s3_use_path_style           = true
  endpoints {
    acm              = "http://aws:4566"
    cloudwatch       = "http://aws:4566"
    cognitoidp       = "http://aws:4566"
    ec2              = "http://aws:4566"
    ecr              = "http://aws:4566"
    ecs              = "http://aws:4566"
    elbv2            = "http://aws:4566"
    firehose         = "http://aws:4566"
    iam              = "http://aws:4566"
    kinesis          = "http://aws:4566"
    kms              = "http://aws:4566"
    lambda           = "http://aws:4566"
    logs             = "http://aws:4566"
    rds              = "http://aws:4566"
    s3               = "http://aws:4566"
    scheduler        = "http://aws:4566"
    secretsmanager   = "http://aws:4566"
    servicediscovery = "http://aws:4566"
    sns              = "http://aws:4566"
    sqs              = "http://aws:4566"
    ssm              = "http://aws:4566"
    sts              = "http://aws:4566"
    wafv2            = "http://aws:4566"
  }
}
