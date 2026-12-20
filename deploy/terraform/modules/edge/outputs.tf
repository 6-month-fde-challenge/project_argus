output "alb_arn" { value = aws_lb.this.arn }
output "alb_arn_suffix" { value = aws_lb.this.arn_suffix }
output "console_url" { value = "https://${local.console_host}" }

output "target_group_arns" {
  description = "console, stream, mlflow => target group ARN"
  value       = { for k, t in aws_lb_target_group.this : k => t.arn }
}

output "target_group_arn_suffixes" { value = { for k, t in aws_lb_target_group.this : k => t.arn_suffix } }

output "https_listener_arn" {
  description = "The ECS services attach to the target groups once this listener forwards to them"
  value       = aws_lb_listener.https.arn
}

output "cognito" {
  value = {
    user_pool_id = aws_cognito_user_pool.this.id
    client_id    = aws_cognito_user_pool_client.alb.id
    domain       = "${aws_cognito_user_pool_domain.this.domain}.auth.${var.region}.amazoncognito.com"
    groups       = sort([for g in aws_cognito_user_group.this : g.name])
  }
}
