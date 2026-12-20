output "vpc_id" { value = aws_vpc.this.id }
output "public_subnet_ids" { value = aws_subnet.public[*].id }
output "private_subnet_ids" { value = aws_subnet.private[*].id }

output "app_subnet_ids" {
  description = "Where the Fargate tasks and the GPU host run: private with a NAT, else public"
  value       = local.nat ? aws_subnet.private[*].id : aws_subnet.public[*].id
}

output "assign_public_ip" {
  description = "Without a NAT the tasks and the GPU host need a public IP for their outbound calls"
  value       = !local.nat
}

output "security_group_ids" {
  description = "role => security group id (alb, stream, console, mlflow, gpu, rds, dataset, lambda, endpoints)"
  value       = local.sg
}

output "egress_ready" {
  description = "Exists once the outbound path (S3 endpoint, NAT route) is in place: the GPU host waits for it"
  value       = concat([aws_vpc_endpoint.s3.id], aws_route.private_nat[*].id)
}
