# RDS PostgreSQL for MLflow's tracking store and model registry: the smallest class, single-AZ, 20 GB gp3, encrypted,
# private subnets, reachable from MLflow only. Removed with the stack: no final snapshot, no deletion protection
# (the registry can be rebuilt from the bundles in S3: re-upload them with `hs.py handover <run>`).

resource "aws_db_subnet_group" "mlflow" {
  name       = "${local.name}-mlflow"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_parameter_group" "mlflow" {
  name   = "${local.name}-mlflow"
  family = "postgres17"
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
}

resource "aws_db_instance" "mlflow" {
  identifier                 = "${local.name}-mlflow"
  engine                     = "postgres"
  engine_version             = "17"
  instance_class             = var.db_instance_class
  allocated_storage          = 20
  storage_type               = "gp3"
  storage_encrypted          = true
  db_name                    = "mlflow"
  username                   = "mlflow"
  password                   = random_password.app["MLFLOW_DB_PASSWORD"].result
  db_subnet_group_name       = aws_db_subnet_group.mlflow.name
  parameter_group_name       = aws_db_parameter_group.mlflow.name
  vpc_security_group_ids     = [aws_security_group.rds.id]
  publicly_accessible        = false
  multi_az                   = false
  backup_retention_period    = 1
  skip_final_snapshot        = true
  deletion_protection        = false
  delete_automated_backups   = true
  apply_immediately          = true
  auto_minor_version_upgrade = true
}
