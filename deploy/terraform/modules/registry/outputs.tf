output "repository_urls" {
  description = "image => repository URL (without a tag)"
  value       = { for k, r in aws_ecr_repository.this : k => r.repository_url }
}
