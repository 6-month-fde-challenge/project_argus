output "instance_id" { value = var.enabled ? data.aws_instance.gpu[0].id : "" }
output "instance_arn" { value = var.enabled ? data.aws_instance.gpu[0].arn : "" }
output "private_ip" { value = var.enabled ? data.aws_instance.gpu[0].private_ip : "" }
output "instance_type" { value = var.enabled ? data.aws_instance.gpu[0].instance_type : "" }
output "availability_zone" { value = var.enabled ? data.aws_instance.gpu[0].availability_zone : "" }
output "log_group_name" { value = aws_cloudwatch_log_group.gpu.name }
