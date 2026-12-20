output "cluster_name" { value = aws_ecs_cluster.this.name }

output "service_names" {
  description = "stream, console, mlflow => ECS service name"
  value = {
    stream  = aws_ecs_service.stream.name
    console = aws_ecs_service.console.name
    mlflow  = aws_ecs_service.mlflow.name
  }
}

output "log_group_names" {
  description = "stream, console, mlflow => CloudWatch log group"
  value       = { for k, g in aws_cloudwatch_log_group.ecs : k => g.name }
}

output "stream_url" { value = local.stream_url }
