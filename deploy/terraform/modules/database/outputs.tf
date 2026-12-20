output "address" { value = aws_db_instance.this.address }
output "port" { value = aws_db_instance.this.port }
output "username" { value = aws_db_instance.this.username }
output "identifier" { value = aws_db_instance.this.identifier }

output "admin_database" {
  description = "The database the instance was created with (mlflow): where the dataset Lambda connects to create argus_data"
  value       = aws_db_instance.this.db_name
}

output "dataset_database" { value = local.dataset_database }
