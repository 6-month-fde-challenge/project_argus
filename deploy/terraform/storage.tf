# S3 (every bucket private, encrypted, removed with the stack: force_destroy):
#   data    <name>-data-<account>    holdout/*.parquet the producer replays (ops.py dataset)
#   audit   <name>-audit-<account>   decisions/... from Kinesis Firehose (NFR-11), Object Lock (audit_lock_mode / _days)
#   models  <name>-models-<account>  handover/<run>/  what a training VM uploads (upload-only key, below); live/ = its
#                                                     progress while it trains (the console shows it)
#                                    models/<run>/    bundles the registrar verified (the GPU host serves from here)
#                                    mlflow/          MLflow artefacts;  code/  the serving code;  reports/  MLOPS-03
#                                    data/            the serving dataset (ops.py dataset; the GPU host syncs it)
#                                    retrain/<run>/env  a training VM's .env (secrets; read by the VM once through a
#                                                     presigned URL, deleted with the VM, expires after 1 day)
#   logs    <name>-logs-<account>    S3 server access logs of the model bucket (NFR-08: every model download logged)
# KMS: one customer key for the model bucket and the secrets (deleted 7 days after `destroy`, the shortest AWS allows).

resource "aws_kms_key" "this" {
  description             = "${local.name}: models and secrets"
  deletion_window_in_days = 7
  enable_key_rotation     = true
}

resource "aws_kms_alias" "this" {
  name          = "alias/${local.name}"
  target_key_id = aws_kms_key.this.key_id
}

locals {
  buckets = {
    data   = "${local.name}-data-${local.account}"
    audit  = "${local.name}-audit-${local.account}"
    models = "${local.name}-models-${local.account}"
    logs   = "${local.name}-logs-${local.account}"
  }
}

resource "aws_s3_bucket" "this" {
  for_each            = local.buckets
  bucket              = each.value
  force_destroy       = true # `ops.py down` removes this project completely (it empties the locked audit bucket first)
  object_lock_enabled = each.key == "audit"
}

resource "aws_s3_bucket_public_access_block" "this" {
  for_each                = aws_s3_bucket.this
  bucket                  = each.value.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "this" {
  for_each = aws_s3_bucket.this
  bucket   = each.value.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  for_each = aws_s3_bucket.this
  bucket   = each.value.id
  rule {
    # the model bucket with the customer key; the others with S3-managed keys (Firehose and access logging need no grant)
    apply_server_side_encryption_by_default {
      sse_algorithm     = each.key == "models" ? "aws:kms" : "AES256"
      kms_master_key_id = each.key == "models" ? aws_kms_key.this.arn : null
    }
    bucket_key_enabled = each.key == "models"
  }
}

resource "aws_s3_bucket_versioning" "this" {
  for_each = { for k, v in aws_s3_bucket.this : k => v if contains(["audit", "models"], k) }
  bucket   = each.value.id
  versioning_configuration { status = "Enabled" }
}

# NFR-11: decisions cannot be altered or deleted before their retention ends
resource "aws_s3_bucket_object_lock_configuration" "audit" {
  bucket = aws_s3_bucket.this["audit"].id
  rule {
    default_retention {
      mode = var.audit_lock_mode
      days = var.audit_lock_days
    }
  }
  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_lifecycle_configuration" "audit" {
  bucket = aws_s3_bucket.this["audit"].id
  rule {
    id     = "audit-retention"
    status = "Enabled"
    filter {}
    transition {
      days          = 90
      storage_class = "GLACIER_IR"
    }
    expiration { days = var.audit_retention_days }
    noncurrent_version_expiration { noncurrent_days = 30 }
  }
  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_lifecycle_configuration" "models" {
  bucket = aws_s3_bucket.this["models"].id
  rule {
    id     = "handover-cleanup" # the registrar copies bundles to models/; what stays in handover/ is debris
    status = "Enabled"
    filter { prefix = "handover/" }
    expiration { days = 14 }
    abort_incomplete_multipart_upload { days_after_initiation = 2 }
  }
  rule {
    id     = "retrain-env" # a training VM's .env copy (secrets): the retrain Lambda deletes it with the VM; this is the backstop
    status = "Enabled"
    filter { prefix = "retrain/" }
    expiration { days = 1 }
    noncurrent_version_expiration { noncurrent_days = 1 }
  }
  rule {
    id     = "old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration { noncurrent_days = 30 }
  }
  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_lifecycle_configuration" "logs" {
  bucket = aws_s3_bucket.this["logs"].id
  rule {
    id     = "expire"
    status = "Enabled"
    filter {}
    expiration { days = 400 }
  }
}

# NFR-08: every read of a model file is logged
resource "aws_s3_bucket_logging" "models" {
  bucket        = aws_s3_bucket.this["models"].id
  target_bucket = aws_s3_bucket.this["logs"].id
  target_prefix = "models-access/"
}

resource "aws_s3_bucket_policy" "logs" {
  bucket = aws_s3_bucket.this["logs"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Sid       = "S3ServerAccessLogs", Effect = "Allow", Principal = { Service = "logging.s3.amazonaws.com" },
    Action    = "s3:PutObject", Resource = "${aws_s3_bucket.this["logs"].arn}/models-access/*",
    Condition = { StringEquals = { "aws:SourceAccount" = local.account }, ArnLike = { "aws:SourceArn" = aws_s3_bucket.this["models"].arn } }
  }] })
}

# TLS only, on every bucket
resource "aws_s3_bucket_policy" "tls" {
  for_each = { for k, v in aws_s3_bucket.this : k => v if k != "logs" }
  bucket   = each.value.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Sid       = "TlsOnly", Effect = "Deny", Principal = "*", Action = "s3:*",
    Resource  = [each.value.arn, "${each.value.arn}/*"],
    Condition = { Bool = { "aws:SecureTransport" = "false" } }
  }] })
}

# ---------------------------------------------------------------- the training VM's upload-only key (Hyperstack -> S3)
# Hyperstack is outside AWS, so it cannot assume a role: one IAM user whose key may ONLY write under handover/
# (no read, no list, no delete). `python deploy/ops.py handover-env` prints the lines for .env.
resource "aws_iam_user" "handover" {
  name = "${local.name}-handover"
}

resource "aws_iam_user_policy" "handover" {
  name = "${local.name}-handover"
  user = aws_iam_user.handover.name
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"],
    Resource = "${aws_s3_bucket.this["models"].arn}/handover/*" },
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.this["models"].arn, # `aws s3 sync` lists first
    Condition = { StringLike = { "s3:prefix" = ["handover/*"] } } },
    # Decrypt: S3 needs it to complete a multipart (large file) upload with SSE-KMS; the key still cannot read objects
    { Effect = "Allow", Action = ["kms:GenerateDataKey", "kms:Encrypt", "kms:Decrypt"], Resource = aws_kms_key.this.arn },
  ] })
}

resource "aws_iam_access_key" "handover" {
  user = aws_iam_user.handover.name
}
