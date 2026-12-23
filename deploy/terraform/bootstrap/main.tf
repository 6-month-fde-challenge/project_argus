# The bootstrap: what must exist before the main stack can be planned. Run by `python deploy/ops.py up` / `bootstrap`.
#   - the S3 bucket that holds every Terraform state of the project (versioned, encrypted, private, TLS only):
#       <project>/<environment>/terraform.tfstate   the main stack
#       <project>/bootstrap/terraform.tfstate       this stack itself: ops.py creates the bucket with a local state
#                                                   once, then moves the state into it, so any operator machine (and
#                                                   `down --all`) works from the same state
#   - GitHub Actions OIDC provider (only if the account has none yet)
#   - the IAM role GitHub Actions assumes to plan and deploy: only from this repository's `production-plan` (builds and
#     plans) and `production` (applies the reviewed plan) environments, which this stack restricts to the main branch.
#     It may use only the AWS services the stack is made of, only in var.region, S3 only for the project's buckets,
#     and IAM only for names starting with "<project>-". No AWS keys live in GitHub.
#   - the GitHub side of CI/CD (when var.manage_github): the two environments (main branch only, `production` waits for
#     a reviewer) and the repository variables deploy.yml / destroy.yml read (AWS_ROLE_ARN, AWS_REGION, PROJECT,
#     ENVIRONMENT, ALLOWED_CIDRS, TF_VARS). ops.py passes the operator's `gh` login as GITHUB_TOKEN for the run only:
#     no GitHub token is stored anywhere. So `up` creates them and `down --all` removes them, like every other resource.
# Destroy it last: `python deploy/ops.py down --all` (moves this state back to a local file first: the bucket goes too).

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "~> 6.70" }
    github = { source = "integrations/github", version = "~> 6.6" }
  }
  backend "s3" {} # bucket / key / region from deploy/ops.py (the first run: a local state, moved here right after)
}

variable "region" {
  type    = string
  default = "ap-south-1"
}
variable "project" {
  type    = string
  default = "argus"
}
variable "github_repo" {
  description = "owner/repo that may deploy, e.g. 6-month-fde-challenge/project_argus ('' = no CI role)"
  type        = string
  default     = ""
}
variable "manage_github" {
  description = "true: this stack owns the repository's CI environments and variables (ops.py: when `gh` is logged in)"
  type        = bool
  default     = false
}
variable "environment" {
  description = "the main stack's environment CI deploys (repository variable ENVIRONMENT)"
  type        = string
  default     = "prod"
}
variable "allowed_cidrs" {
  description = "JSON list of who may open the console, as `up` used it (repository variable ALLOWED_CIDRS)"
  type        = string
  default     = ""
}
variable "tf_vars" {
  description = "JSON object of the operator's other TF_VAR_* values, so CI deploys with the same settings (TF_VARS)"
  type        = string
  default     = "{}"
}
variable "require_review" {
  description = "`production` waits for a reviewer (the operator). Needs a public repository or a paid GitHub plan"
  type        = bool
  default     = true
}
variable "create_oidc_provider" {
  description = "false when the account already has token.actions.githubusercontent.com (ops.py detects this)"
  type        = bool
  default     = true
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = var.project, ManagedBy = "terraform", Stack = "bootstrap" }
  }
}

# token: GITHUB_TOKEN, set by ops.py from `gh auth token` for this run only. Without manage_github nothing here calls
# GitHub (no resource, no data source, no owner to look up), so the stack also plans with no token at all.
provider "github" {
  owner = local.gh ? split("/", var.github_repo)[0] : ""
}

data "aws_caller_identity" "me" {}

locals {
  account = data.aws_caller_identity.me.account_id
  ci      = var.github_repo != ""
  gh      = local.ci && var.manage_github
  repo    = local.ci ? split("/", var.github_repo)[1] : ""
  oidc_arn = var.create_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : (
  "arn:aws:iam::${local.account}:oidc-provider/token.actions.githubusercontent.com")
}

# ---------------------------------------------------------------- state bucket
resource "aws_s3_bucket" "state" {
  #checkov:skip=CKV_AWS_144:the CRD keeps everything in ap-south-1: no replication to another region
  #checkov:skip=CKV2_AWS_62:nothing consumes the state bucket's events
  #checkov:skip=CKV_AWS_18:access to the state is recorded by CloudTrail (data events) where the account enables it; no log bucket exists before the stack
  bucket        = "${var.project}-tfstate-${local.account}-${var.region}"
  force_destroy = true
}

# TLS only
resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Sid       = "TlsOnly", Effect = "Deny", Principal = "*", Action = "s3:*",
    Resource  = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"],
    Condition = { Bool = { "aws:SecureTransport" = "false" } }
  }] })
}

# every earlier state is kept 90 days (a broken apply can be rolled back to it)
resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "old-states"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration { noncurrent_days = 90 }
    abort_incomplete_multipart_upload { days_after_initiation = 2 }
  }
  depends_on = [aws_s3_bucket_versioning.state]
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "aws:kms" } # the AWS-managed S3 key
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# ---------------------------------------------------------------- GitHub OIDC + deploy role
resource "aws_iam_openid_connect_provider" "github" {
  count          = var.create_oidc_provider ? 1 : 0
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "github" {
  count = local.ci ? 1 : 0
  name  = "${var.project}-github-deploy"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.oidc_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        # only jobs of the `production-plan` and `production` environments (deploy.yml, destroy.yml); this stack
        # restricts both to the main branch (below), so a workflow on another branch or a pull request can never assume it
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
        }
        StringLike = {
          "token.actions.githubusercontent.com:sub" = [for e in ["production-plan", "production"] : "repo:${var.github_repo}:environment:${e}"]
        }
      }
    }]
  })
}

# What the stack is made of, and nothing else: these services, in var.region only. A next tightening (resource-level
# ARNs per action) is best generated from real use: IAM Access Analyzer -> "Generate policy" from the role's CloudTrail
# activity after a few deployments (deploy/README.md, section 9).
locals {
  regional_services = [
    "acm", "cloudwatch", "cognito-idp", "ec2", "ecr", "ecs", "elasticloadbalancing", "firehose", "kinesis", "kms",
    "lambda", "logs", "rds", "scheduler", "secretsmanager", "servicediscovery", "sns", "ssm", "tag", "wafv2",
  ]
}

resource "aws_iam_role_policy" "stack" {
  #checkov:skip=CKV_AWS_355:the deploy role creates the stack's resources, whose ARNs do not exist before; limited by service and region
  #checkov:skip=CKV_AWS_290:writes are limited to the stack's services in var.region (S3 to the project's buckets)
  #checkov:skip=CKV_AWS_289:the role must manage the stack's own resource policies (buckets, topics, keys)
  #checkov:skip=CKV_AWS_288:reads are needed to plan (refresh) every resource of the stack
  #checkov:skip=CKV_AWS_286:privilege escalation is prevented by the IAM statements of iam_scoped
  #checkov:skip=CKV_AWS_287:credentials exposure is limited to the stack's own resources
  count = local.ci ? 1 : 0
  name  = "${var.project}-stack-services"
  role  = aws_iam_role.github[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "StackServicesInRegion"
        Effect    = "Allow"
        Action    = [for s in local.regional_services : "${s}:*"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Sid      = "ProjectBuckets" # the state, data, audit, models and logs buckets: <project>-*
        Effect   = "Allow"
        Action   = "s3:*"
        Resource = ["arn:aws:s3:::${var.project}-*", "arn:aws:s3:::${var.project}-*/*"]
      },
      { Sid = "ListBuckets", Effect = "Allow", Action = ["s3:ListAllMyBuckets", "s3:GetBucketLocation"], Resource = "*" },
      {
        Sid    = "CloudMapPrivateDns" # Cloud Map creates the private hosted zone <name>.local (Route 53 is global)
        Effect = "Allow"
        Action = ["route53:CreateHostedZone", "route53:DeleteHostedZone", "route53:GetHostedZone", "route53:ListHostedZonesByName",
          "route53:ChangeResourceRecordSets", "route53:ListResourceRecordSets", "route53:GetChange", "route53:UpdateHostedZoneComment",
        "route53:ChangeTagsForResource", "route53:ListTagsForResource"]
        Resource = "*"
      },
      { Sid = "WhoAmI", Effect = "Allow", Action = ["sts:GetCallerIdentity"], Resource = "*" },
    ]
  })
}

resource "aws_iam_role_policy" "iam_scoped" {
  #checkov:skip=CKV2_AWS_40:iam:* only on names starting with <project>-, never on the deploy role itself (deny below)
  #checkov:skip=CKV_AWS_289:only the stack's own roles, policies, instance profile and hand-over user
  #checkov:skip=CKV_AWS_355:iam:Get*/List* (read) and CreateServiceLinkedRole have no narrower resource
  #checkov:skip=CKV_AWS_290:IAM reads and service-linked roles cannot be scoped to a name prefix
  #checkov:skip=CKV_AWS_286:escalation is denied: no change to the deploy role, only the listed managed policies may be attached
  count = local.ci ? 1 : 0
  name  = "${var.project}-iam-scoped"
  role  = aws_iam_role.github[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ManageOnlyProjectIam"
        Effect = "Allow"
        Action = "iam:*"
        Resource = [
          "arn:aws:iam::${local.account}:role/${var.project}-*",
          "arn:aws:iam::${local.account}:policy/${var.project}-*",
          "arn:aws:iam::${local.account}:user/${var.project}-*",             # the hand-over upload-only key
          "arn:aws:iam::${local.account}:instance-profile/${var.project}-*", # the GPU serving host
        ]
      },
      { Sid = "ReadIam", Effect = "Allow", Action = ["iam:Get*", "iam:List*"], Resource = "*" },
      { Sid = "ServiceLinkedRoles", Effect = "Allow", Action = "iam:CreateServiceLinkedRole", Resource = "*" },
      {
        # the deploy role matches "${var.project}-*" too: it must never change its own permissions or trust
        Sid      = "NeverChangeItself"
        Effect   = "Deny"
        Action   = ["iam:Put*", "iam:Attach*", "iam:Detach*", "iam:Delete*", "iam:Update*", "iam:Tag*", "iam:Untag*"]
        Resource = "arn:aws:iam::${local.account}:role/${var.project}-github-deploy"
      },
      {
        # project roles get the project's own policies and the AWS-managed policies the stack uses, never more
        Sid      = "OnlyProjectOrEcsPolicies"
        Effect   = "Deny"
        Action   = "iam:AttachRolePolicy"
        Resource = "*"
        Condition = { ArnNotLike = { "iam:PolicyARN" = [
          "arn:aws:iam::${local.account}:policy/${var.project}-*",
          "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy",
          "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",                 # GPU host: Session Manager, Run Command
          "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole", # registrar + dataset Lambdas in the VPC
        ] } }
      },
    ]
  })
}

# ---------------------------------------------------------------- GitHub: CI environments and repository variables
# Industry practice: the CI wiring is code too, so `down --all` leaves nothing behind in GitHub (before, ops.py set
# these with `gh` and nothing removed them).
locals {
  ci_environments = local.gh ? { "production-plan" = false, "production" = var.require_review } : {} # name -> reviewed
  # the role's ARN is known only after apply: it is merged in, never filtered, so for_each's keys are always known
  ci_variables = local.gh ? merge({ AWS_ROLE_ARN = aws_iam_role.github[0].arn }, { for k, v in {
    AWS_REGION    = var.region
    PROJECT       = var.project
    ENVIRONMENT   = var.environment
    ALLOWED_CIDRS = var.allowed_cidrs
    TF_VARS       = var.tf_vars
  } : k => v if v != "" }) : {} # GitHub refuses an empty variable
}

data "github_user" "operator" { # the reviewer of `production`: whoever runs `up` (the `gh` login)
  count    = local.gh ? 1 : 0
  username = ""
}

resource "github_repository_environment" "ci" {
  for_each    = local.ci_environments
  repository  = local.repo
  environment = each.key
  dynamic "reviewers" {
    for_each = each.value ? [1] : []
    content {
      users = [tonumber(data.github_user.operator[0].id)]
    }
  }
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "main_only" {
  for_each       = github_repository_environment.ci
  repository     = local.repo
  environment    = each.value.environment
  branch_pattern = "main"
}

resource "github_actions_variable" "ci" {
  for_each      = local.ci_variables
  repository    = local.repo
  variable_name = each.key
  value         = each.value
}

output "state_bucket" { value = aws_s3_bucket.state.bucket }
output "github_role_arn" { value = local.ci ? aws_iam_role.github[0].arn : "" }
output "region" { value = var.region }
output "github_variables" { value = sort(keys(local.ci_variables)) }
