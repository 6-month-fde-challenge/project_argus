output "kms_key_arn" { value = aws_kms_key.this.arn }

output "buckets" {
  description = "kind (data, audit, models, logs) => { name, arn }"
  value       = { for k, b in aws_s3_bucket.this : k => { name = b.bucket, arn = b.arn } }
}

output "dataset_key" {
  description = "The dataset archive in the data bucket: training VMs unpack it, the GPU host builds its serving data from it"
  value       = local.dataset_key
}

output "handover_key_id" { value = aws_iam_access_key.handover.id }

output "handover_key_secret" {
  value     = aws_iam_access_key.handover.secret
  sensitive = true
}

output "logs_bucket_ready" {
  description = "The logs bucket accepts the load balancer's access logs (the edge module enables them after this)"
  value       = aws_s3_bucket_policy.logs.id
}
