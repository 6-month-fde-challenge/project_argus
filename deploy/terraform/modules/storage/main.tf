# S3 (every bucket private, encrypted, removed with the stack: force_destroy):
#   data    <name>-data-<account>    dataset/<version>/data/  the ARGUS dataset (argus_sample_data/ingest.py, run by
#                                                     ops.py deploy): table shards, training files, manifest
#                                    dataset/argus-sample-data.tar.gz  the same in one archive: a training VM unpacks it
#                                                     (presigned URL), the GPU host builds its serving data from it
#                                    holdout/*.parquet  the labelled holdout the stream producer replays
#   audit   <name>-audit-<account>   decisions/... from Kinesis Firehose (NFR-11), Object Lock (audit_lock_mode / _days)
#                                    scoring-audit/<instance id>/...  the Fraud Model API's own audit log (feature vectors,
#                                                     logits, ALLOW explanations) in gzip chunks from the GPU host
#   models  <name>-models-<account>  handover/<run>/  what a training VM uploads (upload-only key, below); live/ = its
#                                                     progress while it trains (the console shows it)
#                                    models/<run>/    bundles the registrar verified (the GPU host serves from here)
#                                    mlflow/          MLflow artefacts;  code/  the serving code;  reports/  MLOPS-03
#                                    retrain/<run>/env  a training VM's .env (secrets; read by the VM once through a
#                                                     presigned URL, deleted with the VM, expires after 1 day)
#   logs    <name>-logs-<account>    access logs: models-access/, audit-access/, data-access/ (S3 server access logs,
#                                    NFR-08: every model download logged) and alb/ (the load balancer's access logs)
# KMS: one customer key for the data, audit and model buckets, the secrets, the log groups and the alerts topic
# (deleted 7 days after `destroy`, the shortest AWS allows; 30 with protect_data). The logs bucket uses S3-managed keys:
# AWS delivers access logs only to such a bucket.
# protect_data = true keeps the data when the stack is destroyed: buckets must be emptied by hand first.
# Data never leaves ap-south-1 (CRD): no cross-region replication.

resource "aws_kms_key" "this" {
  description             = "${var.name}: data, models, audit, secrets, logs"
  deletion_window_in_days = var.protect_data ? 30 : 7
  enable_key_rotation     = true
  policy                  = data.aws_iam_policy_document.kms.json
}

# Who may use the key: the account's IAM (each role's own policy then grants it, as for any AWS key), and the two AWS
# services that encrypt with it on the stack's behalf: CloudWatch Logs (the log groups) and CloudWatch alarms (they
# publish to the encrypted alerts topic).
data "aws_iam_policy_document" "kms" {
  #checkov:skip=CKV_AWS_111:a key policy's Resource "*" means this key itself; the services are limited by conditions
  #checkov:skip=CKV_AWS_109:the account root statement is AWS's required default: IAM policies then grant use of the key
  #checkov:skip=CKV_AWS_356:in a key policy "*" is the key, not every resource
  statement {
    sid       = "AccountIam"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${var.account_id}:root"]
    }
  }
  statement {
    sid       = "CloudWatchLogs"
    actions   = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:aws:logs:${var.region}:${var.account_id}:log-group:*"]
    }
  }
  statement {
    sid       = "CloudWatchAlarmsToSns"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
  }
}

resource "aws_kms_alias" "this" {
  name          = "alias/${var.name}"
  target_key_id = aws_kms_key.this.key_id
}

locals {
  buckets = {
    data   = "${var.name}-data-${var.account_id}"
    audit  = "${var.name}-audit-${var.account_id}"
    models = "${var.name}-models-${var.account_id}"
    logs   = "${var.name}-logs-${var.account_id}"
  }
  dataset_key = "dataset/argus-sample-data.tar.gz" # = argus_sample_data/ingest.py ARCHIVE_KEY (a test compares them)
}

resource "aws_s3_bucket" "this" {
  #checkov:skip=CKV_AWS_144:the CRD keeps all data in ap-south-1: no replication to another region
  #checkov:skip=CKV2_AWS_62:only the model bucket has a consumer of its events (the registrar, functions module)
  #checkov:skip=CKV2_AWS_6:every bucket has its public access block (below; Checkov does not follow for_each)
  #checkov:skip=CKV2_AWS_61:every bucket has a lifecycle configuration (below; Checkov does not follow for_each)
  #checkov:skip=CKV_AWS_18:every bucket but logs itself logs its access to the logs bucket (below)
  #checkov:skip=CKV_AWS_21:versioning on data, audit and models; access logs are append-only and expire
  #checkov:skip=CKV_AWS_145:the logs bucket must use S3-managed keys (AWS log delivery); the others use the KMS key
  for_each            = local.buckets
  bucket              = each.value
  force_destroy       = !var.protect_data # `ops.py down` removes this project completely (it empties the locked audit bucket first)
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
    # the customer key; the logs bucket S3-managed (AWS delivers access logs only to such a bucket)
    apply_server_side_encryption_by_default {
      sse_algorithm     = each.key == "logs" ? "AES256" : "aws:kms"
      kms_master_key_id = each.key == "logs" ? null : aws_kms_key.this.arn
    }
    bucket_key_enabled = each.key != "logs"
  }
}

resource "aws_s3_bucket_versioning" "this" {
  for_each = { for k, v in aws_s3_bucket.this : k => v if k != "logs" }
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
    abort_incomplete_multipart_upload { days_after_initiation = 2 }
  }
  depends_on = [aws_s3_bucket_versioning.this]
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket = aws_s3_bucket.this["data"].id
  rule {
    id     = "old-versions" # a re-uploaded dataset replaces its files: the previous copies go after 30 days
    status = "Enabled"
    filter {}
    noncurrent_version_expiration { noncurrent_days = 30 }
    abort_incomplete_multipart_upload { days_after_initiation = 2 }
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
    abort_incomplete_multipart_upload { days_after_initiation = 2 }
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
    abort_incomplete_multipart_upload { days_after_initiation = 2 }
  }
}

# NFR-08: every read of a model file is logged; the audit archive and the dataset too
locals {
  logged = ["models", "audit", "data"]
}

resource "aws_s3_bucket_logging" "this" {
  for_each      = toset(local.logged)
  bucket        = aws_s3_bucket.this[each.key].id
  target_bucket = aws_s3_bucket.this["logs"].id
  target_prefix = "${each.key}-access/"
}

# the load balancer's log delivery account in this region (AWS's own, per region)
data "aws_elb_service_account" "this" {}

# who may write to the logs bucket: S3 (access logs of the logged buckets) and the load balancer (alb/); TLS only
resource "aws_s3_bucket_policy" "logs" {
  bucket = aws_s3_bucket.this["logs"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Sid    = "S3ServerAccessLogs", Effect = "Allow", Principal = { Service = "logging.s3.amazonaws.com" },
      Action = "s3:PutObject", Resource = [for k in local.logged : "${aws_s3_bucket.this["logs"].arn}/${k}-access/*"],
    Condition = { StringEquals = { "aws:SourceAccount" = var.account_id }, ArnLike = { "aws:SourceArn" = [for k in local.logged : aws_s3_bucket.this[k].arn] } } },
    { Sid = "LoadBalancerAccessLogs", Effect = "Allow", Principal = { AWS = data.aws_elb_service_account.this.arn },
    Action = "s3:PutObject", Resource = "${aws_s3_bucket.this["logs"].arn}/alb/AWSLogs/${var.account_id}/*" },
    { Sid      = "TlsOnly", Effect = "Deny", Principal = "*", Action = "s3:*",
      Resource = [aws_s3_bucket.this["logs"].arn, "${aws_s3_bucket.this["logs"].arn}/*"],
    Condition = { Bool = { "aws:SecureTransport" = "false" } } },
  ] })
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
# (no read, no list, no delete). `python deploy/ops.py handover-env --write` puts them in .env.
resource "aws_iam_user" "handover" {
  #checkov:skip=CKV_AWS_273:a machine outside AWS (Hyperstack) cannot use SSO or assume a role: an upload-only key
  name = "${var.name}-handover"
}

resource "aws_iam_user_policy" "handover" {
  #checkov:skip=CKV_AWS_40:the one user of the stack, with one inline policy: upload to handover/ only
  name = "${var.name}-handover"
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
