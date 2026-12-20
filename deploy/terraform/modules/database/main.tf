# RDS PostgreSQL 17, two databases on one instance:
#   mlflow      MLflow's tracking store and model registry (created with the instance)
#   argus_data  the dataset's 14 tables, created and loaded by the dataset Lambda from argus_sample_data/sql/argus_dataset.sql
# Encrypted, TLS only (rds.force_ssl), private subnets, reachable from MLflow and the dataset Lambda only (network module).
# protect_data = false (default): the smallest footprint that `ops.py down` removes completely: 1 day of backups, no
# final snapshot (the registry can be rebuilt from the bundles in S3: `hs.py handover <run>`; the dataset from S3:
# `python deploy/ops.py dataset`). protect_data = true: deletion protection, 7 days of backups, a final snapshot.

locals {
  dataset_database = "argus_data" # the database argus_sample_data/ingest.py and the dataset Lambda load
}

resource "aws_db_subnet_group" "this" {
  name       = "${var.name}-mlflow"
  subnet_ids = var.subnet_ids
}

resource "aws_db_parameter_group" "this" {
  name   = "${var.name}-mlflow"
  family = "postgres17"
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
  parameter {
    name  = "log_min_duration_statement" # slow statements (> 1 s) are logged
    value = "1000"
  }
}

resource "aws_db_instance" "this" {
  #checkov:skip=CKV_AWS_157:Multi-AZ is db_multi_az, per environment (twice the cost)
  #checkov:skip=CKV_AWS_293:deletion protection follows protect_data, per environment
  #checkov:skip=CKV_AWS_161:MLflow connects with the password from Secrets Manager; IAM tokens expire every 15 minutes
  #checkov:skip=CKV_AWS_118:enhanced monitoring needs one more role and costs per second; CloudWatch's basic metrics suffice at this size
  #checkov:skip=CKV_AWS_353:Performance Insights is not offered for the micro class
  #checkov:skip=CKV_AWS_129:exported logs would create log groups outside Terraform that a destroy leaves behind; slow statements stay in the RDS log
  identifier                          = "${var.name}-mlflow"
  engine                              = "postgres"
  engine_version                      = "17"
  instance_class                      = var.instance_class
  allocated_storage                   = 20
  max_allocated_storage               = 100 # grows by itself when the dataset or the registry needs more
  storage_type                        = "gp3"
  storage_encrypted                   = true
  db_name                             = "mlflow"
  username                            = "mlflow"
  password                            = var.password
  db_subnet_group_name                = aws_db_subnet_group.this.name
  parameter_group_name                = aws_db_parameter_group.this.name
  vpc_security_group_ids              = [var.security_group_id]
  publicly_accessible                 = false
  multi_az                            = var.multi_az
  iam_database_authentication_enabled = false # password from Secrets Manager (MLflow), the dataset Lambda's env (README 23)
  backup_retention_period             = var.protect_data ? 7 : 1
  copy_tags_to_snapshot               = true
  skip_final_snapshot                 = !var.protect_data
  final_snapshot_identifier           = var.protect_data ? "${var.name}-mlflow-final" : null
  deletion_protection                 = var.protect_data
  delete_automated_backups            = !var.protect_data
  apply_immediately                   = true
  auto_minor_version_upgrade          = true
}
