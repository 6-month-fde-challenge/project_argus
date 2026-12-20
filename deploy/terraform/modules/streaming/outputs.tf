output "stream_names" {
  description = "transactions, decisions => stream name"
  value       = { for k, s in aws_kinesis_stream.this : k => s.name }
}

output "stream_arns" { value = [for s in aws_kinesis_stream.this : s.arn] }
output "firehose_name" { value = aws_kinesis_firehose_delivery_stream.audit.name }
