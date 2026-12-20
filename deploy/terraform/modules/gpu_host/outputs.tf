output "instance_id" { value = var.enabled ? aws_instance.gpu[0].id : "" }
output "instance_arn" { value = var.enabled ? aws_instance.gpu[0].arn : "" }
output "private_ip" { value = var.enabled ? aws_instance.gpu[0].private_ip : "" }
output "log_group_name" { value = aws_cloudwatch_log_group.gpu.name }
