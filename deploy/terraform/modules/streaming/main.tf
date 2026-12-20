# Streaming: Amazon Kinesis Data Streams (the event bus) and Kinesis Data Firehose (the audit archive).
# Kinesis: KMS-encrypted with the AWS managed key; 24 h retention.
# Capacity (festive peak, Capacity Plan: 2,800 TPS): kinesis_mode = "PROVISIONED" with kinesis_shards shards (each
# 1 MB/s or 1,000 records/s in; 1 shard is enough for test traffic), or "ON_DEMAND": AWS adds capacity by itself (from
# 4 MB/s or 4,000 records/s in, doubling with the traffic) - set it before a festive season, switch back after (a mode
# change is allowed twice a day). The stream scorer reads every shard and follows a reshard (stream/argus_stream/bus.py).
# Writes beyond the capacity are throttled: the kinesis-throttled alarm says so.
#   <name>-transactions  producer (simulated Payment API) -> stream scorer
#   <name>-decisions     every scored payment: the transaction's key fields, decision, risk, probability, reason codes,
#                        explanation (REVIEW/BLOCK), model version, latency: the hook for downstream systems; Firehose
#                        archives it to the audit bucket (NFR-11), Athena can query it there; the stream rebuilds its
#                        analytics from it on restart. The feature vector, logit and rules versions are in the GPU
#                        host's audit log, which the host ships to the same bucket (scoring-audit/, gpu_host module).

locals {
  streams = { transactions = 24, decisions = 24 } # name => retention hours
}

resource "aws_kinesis_stream" "this" {
  for_each         = local.streams
  name             = "${var.name}-${each.key}"
  retention_period = each.value
  shard_count      = var.kinesis_mode == "ON_DEMAND" ? null : var.kinesis_shards
  encryption_type  = "KMS"
  kms_key_id       = "alias/aws/kinesis"
  stream_mode_details {
    stream_mode = var.kinesis_mode
  }
}

# ---------------------------------------------------------------- Firehose: decisions stream -> audit bucket
data "aws_iam_policy_document" "firehose_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["firehose.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "firehose" {
  name               = "${var.name}-firehose"
  assume_role_policy = data.aws_iam_policy_document.firehose_assume.json
}

resource "aws_iam_role_policy" "firehose" {
  name = "${var.name}-firehose"
  role = aws_iam_role.firehose.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Resource = aws_kinesis_stream.this["decisions"].arn,
    Action = ["kinesis:DescribeStream", "kinesis:GetShardIterator", "kinesis:GetRecords", "kinesis:ListShards"] },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = "*",
    Condition = { StringEquals = { "kms:ViaService" = "kinesis.${var.region}.amazonaws.com" } } },
    { Effect = "Allow", Action = ["s3:AbortMultipartUpload", "s3:GetBucketLocation", "s3:GetObject", "s3:ListBucket",
      "s3:ListBucketMultipartUploads", "s3:PutObject"],
    Resource = [var.audit_bucket_arn, "${var.audit_bucket_arn}/*"] },
    # the audit bucket is encrypted with the stack's key
    { Effect = "Allow", Action = ["kms:GenerateDataKey", "kms:Decrypt"], Resource = var.kms_key_arn },
    { Effect = "Allow", Action = ["logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.firehose.arn}:*" },
  ] })
}

resource "aws_cloudwatch_log_group" "firehose" {
  #checkov:skip=CKV_AWS_338:retention is log_retention_days per environment; the audit record itself is the S3 archive (5 years)
  name              = "/aws/kinesisfirehose/${var.name}-audit"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}

resource "aws_cloudwatch_log_stream" "firehose" {
  name           = "DestinationDelivery"
  log_group_name = aws_cloudwatch_log_group.firehose.name
}

# Gzip JSON lines, partitioned by day (Parquet would need a Glue schema kept in step with the decision event: the
# auditors and Athena read the JSON directly)
resource "aws_kinesis_firehose_delivery_stream" "audit" {
  name        = "${var.name}-audit"
  destination = "extended_s3"
  kinesis_source_configuration {
    kinesis_stream_arn = aws_kinesis_stream.this["decisions"].arn
    role_arn           = aws_iam_role.firehose.arn
  }
  extended_s3_configuration {
    role_arn            = aws_iam_role.firehose.arn
    bucket_arn          = var.audit_bucket_arn
    prefix              = "decisions/year=!{timestamp:yyyy}/month=!{timestamp:MM}/day=!{timestamp:dd}/"
    error_output_prefix = "errors/!{firehose:error-output-type}/year=!{timestamp:yyyy}/month=!{timestamp:MM}/day=!{timestamp:dd}/"
    compression_format  = "GZIP"
    buffering_interval  = 60
    buffering_size      = 5
    cloudwatch_logging_options {
      enabled         = true
      log_group_name  = aws_cloudwatch_log_group.firehose.name
      log_stream_name = aws_cloudwatch_log_stream.firehose.name
    }
  }
  depends_on = [aws_iam_role_policy.firehose]
}
