# ARGUS on AWS (ap-south-1), Plan D: everything that serves payments runs here; Hyperstack only trains.
# This file only connects the modules (modules/<name>/: main.tf, variables.tf, outputs.tf each), in the order the
# architecture reads: the network, where data lives, its configuration, the database, the event bus, alerts, the front
# door, the images, the GPU host, the functions, the services, and what watches them all. README.md in this folder
# explains the layout, the environments and the state; deploy/README.md how to run it.

data "aws_caller_identity" "me" {}

locals {
  name         = "${var.project}-${var.environment}"
  account_id   = data.aws_caller_identity.me.account_id
  cw_namespace = "Argus/${var.environment}"               # the custom metrics (stream, scoring)
  dns          = "${local.name}.local"                    # Cloud Map: <service>.<name>.local inside the VPC
  mlflow_url   = "http://mlflow.${local.dns}:5000/mlflow" # MLflow runs with --static-prefix /mlflow (the ALB path)
  # the Fraud Model API: the GPU host, or (rehearsal / testing only) another URL; '' = none, the fail-open rule decides
  scoring_url = var.scoring_url_override != "" ? var.scoring_url_override : (
  var.gpu_host_enabled ? "http://${module.gpu_host.private_ip}:8080" : "")
}

# ---------------------------------------------------------------- 1. network: VPC, subnets, NAT, who may talk to whom
module "network" {
  source             = "./modules/network"
  name               = local.name
  region             = var.region
  vpc_cidr           = var.vpc_cidr
  nat_mode           = var.nat_mode
  allowed_cidrs      = var.allowed_cidrs
  log_retention_days = var.log_retention_days
  kms_key_arn        = module.storage.kms_key_arn
}

# ---------------------------------------------------------------- 2. storage: KMS key, the 4 buckets, the hand-over key
module "storage" {
  source               = "./modules/storage"
  name                 = local.name
  region               = var.region
  account_id           = local.account_id
  protect_data         = var.protect_data
  audit_lock_mode      = var.audit_lock_mode
  audit_lock_days      = var.audit_lock_days
  audit_retention_days = var.audit_retention_days
}

# ---------------------------------------------------------------- 3. config: Secrets Manager + SSM parameters
module "config" {
  source       = "./modules/config"
  name         = local.name
  kms_key_arn  = module.storage.kms_key_arn
  protect_data = var.protect_data
}

# ---------------------------------------------------------------- 4. database: RDS PostgreSQL (mlflow, argus_data)
module "database" {
  source            = "./modules/database"
  name              = local.name
  subnet_ids        = module.network.private_subnet_ids
  security_group_id = module.network.security_group_ids["rds"]
  instance_class    = var.db_instance_class
  multi_az          = var.db_multi_az
  password          = module.config.db_password
  protect_data      = var.protect_data
}

# ---------------------------------------------------------------- 5. streaming: Kinesis (transactions, decisions) + Firehose -> audit
module "streaming" {
  source             = "./modules/streaming"
  name               = local.name
  region             = var.region
  kinesis_mode       = var.kinesis_mode
  kinesis_shards     = var.kinesis_shards
  audit_bucket_arn   = module.storage.buckets["audit"].arn
  kms_key_arn        = module.storage.kms_key_arn
  log_retention_days = var.log_retention_days
}

# ---------------------------------------------------------------- 6. notifications: SNS alerts + fraud actions
module "notifications" {
  source      = "./modules/notifications"
  name        = local.name
  alert_email = var.alert_email
  kms_key_arn = module.storage.kms_key_arn
}

# ---------------------------------------------------------------- 7. edge: WAF, load balancer, certificate, Cognito login
module "edge" {
  source             = "./modules/edge"
  name               = local.name
  environment        = var.environment
  region             = var.region
  vpc_id             = module.network.vpc_id
  public_subnet_ids  = module.network.public_subnet_ids
  security_group_id  = module.network.security_group_ids["alb"]
  domain_name        = var.domain_name
  certificate_arn    = var.certificate_arn
  enable_login       = var.enable_login
  protect_data       = var.protect_data
  waf_enabled        = var.waf_enabled
  waf_rate_limit     = var.waf_rate_limit
  kms_key_arn        = module.storage.kms_key_arn
  log_retention_days = var.log_retention_days
  # every request is logged to the logs bucket, once its policy lets the load balancer write
  access_logs_bucket       = module.storage.buckets["logs"].name
  access_logs_bucket_ready = module.storage.logs_bucket_ready
}

# ---------------------------------------------------------------- 8. registry: ECR (created first: images go here before the plan)
module "registry" {
  source       = "./modules/registry"
  name         = local.name
  repositories = ["stream", "platform", "frontend", "mlflow"]
  protect_data = var.protect_data
}

# ---------------------------------------------------------------- 9. GPU host: the Fraud Model API, vLLM, Redis
module "gpu_host" {
  source             = "./modules/gpu_host"
  name               = local.name
  region             = var.region
  enabled            = var.gpu_host_enabled
  instance_types     = var.gpu_instance_type != "" ? [var.gpu_instance_type] : var.gpu_instance_types
  serving            = var.gpu_serving
  spot               = var.gpu_spot
  ami_id             = var.gpu_ami_id
  root_gb            = var.gpu_root_gb
  vllm_image         = var.vllm_image
  serving_config     = var.serving_config
  drift_time         = var.drift_time
  subnet_ids         = var.gpu_zone_index == null ? module.network.app_subnet_ids : [module.network.app_subnet_ids[var.gpu_zone_index]]
  assign_public_ip   = module.network.assign_public_ip
  security_group_id  = module.network.security_group_ids["gpu"]
  egress_ready       = module.network.egress_ready
  log_retention_days = var.log_retention_days
  cw_namespace       = local.cw_namespace
  models_bucket      = module.storage.buckets["models"]
  data_bucket        = module.storage.buckets["data"]
  audit_bucket       = module.storage.buckets["audit"]
  dataset_key        = module.storage.dataset_key
  kms_key_arn        = module.storage.kms_key_arn
  app_secret_arn     = module.config.app_secret_arn
  active_run_param   = module.config.active_run_param
  code_param         = module.config.code_param
  mlflow_url         = local.mlflow_url
}

# ---------------------------------------------------------------- 10. functions: registrar, retrain, dataset, weekly report
module "functions" {
  source              = "./modules/functions"
  name                = local.name
  account_id          = local.account_id
  build_dir           = "${path.root}/.build"
  hyperstack_api_file = "${path.root}/../hyperstack/hyperstack_api.py"
  private_subnet_ids  = module.network.private_subnet_ids
  security_group_ids  = module.network.security_group_ids
  kms_key_arn         = module.storage.kms_key_arn
  models_bucket       = module.storage.buckets["models"]
  data_bucket         = module.storage.buckets["data"]
  dataset_key         = module.storage.dataset_key
  alerts_topic_arn    = module.notifications.alerts_topic_arn
  training_secret_arn = module.config.training_secret_arn
  active_run_param    = module.config.active_run_param
  code_param          = module.config.code_param
  mlflow_url          = local.mlflow_url
  cw_namespace        = local.cw_namespace
  db_password         = module.config.db_password
  database = {
    address          = module.database.address
    port             = module.database.port
    username         = module.database.username
    admin_database   = module.database.admin_database
    dataset_database = module.database.dataset_database
  }
  hyperstack             = var.hyperstack
  training_max_hours     = var.training_max_hours
  laptop_vm_grace_hours  = var.laptop_vm_grace_hours
  retrain_enabled        = var.retrain_enabled
  retrain_monthly_cron   = var.retrain_monthly_cron
  retrain_quarterly_cron = var.retrain_quarterly_cron
  retrain_profile        = var.retrain_profile
  weekly_report_enabled  = var.weekly_report_enabled
  log_retention_days     = var.log_retention_days
}

# ---------------------------------------------------------------- 11. services: ECS Fargate (stream, console, MLflow)
module "services" {
  source             = "./modules/services"
  name               = local.name
  region             = var.region
  image_tag          = var.image_tag
  repository_urls    = module.registry.repository_urls
  aws_cli_image      = var.aws_cli_image
  vpc_id             = module.network.vpc_id
  subnet_ids         = module.network.app_subnet_ids
  assign_public_ip   = module.network.assign_public_ip
  security_group_ids = module.network.security_group_ids
  dns_namespace      = local.dns
  cw_namespace       = local.cw_namespace
  log_retention_days = var.log_retention_days
  kms_key_arn        = module.storage.kms_key_arn
  models_bucket      = module.storage.buckets["models"]
  data_bucket        = module.storage.buckets["data"]
  app_secret_arn     = module.config.app_secret_arn
  app_secret_refs    = module.config.app_secret_refs
  active_run_param   = module.config.active_run_param
  kinesis            = { names = module.streaming.stream_names, arns = module.streaming.stream_arns }
  actions_topic_arn  = module.notifications.actions_topic_arn
  edge = {
    alb_arn            = module.edge.alb_arn
    console_url        = module.edge.console_url
    target_group_arns  = module.edge.target_group_arns
    https_listener_arn = module.edge.https_listener_arn
    cognito            = module.edge.cognito
  }
  enable_login = var.enable_login
  functions = {
    retrain   = { name = module.functions.function_names["retrain"], arn = module.functions.function_arns["retrain"] }
    dataset   = { name = module.functions.function_names["dataset"], arn = module.functions.function_arns["dataset"] }
    registrar = { name = module.functions.function_names["registrar"], arn = module.functions.function_arns["registrar"] }
  }
  gpu_host    = { instance_id = module.gpu_host.instance_id, arn = module.gpu_host.instance_arn, private_ip = module.gpu_host.private_ip }
  scoring_url = local.scoring_url
  mlflow_url  = local.mlflow_url
  db_host     = module.database.address
  db_port     = module.database.port
  stream = {
    scoring_timeout_s   = var.scoring_timeout_s
    scoring_deadline_ms = var.scoring_deadline_ms
    events_per_sec      = var.events_per_sec
    fraud_rate          = var.fraud_rate
    producer_source     = var.producer_source
    batch_size          = var.stream_batch_size
  }
  sizes = {
    stream  = { cpu = var.stream_cpu, memory = var.stream_memory }
    console = { cpu = var.console_cpu, memory = var.console_memory }
    mlflow  = { cpu = var.mlflow_cpu, memory = var.mlflow_memory, workers = var.mlflow_workers }
  }
  fargate_spot = var.fargate_spot
}

# ---------------------------------------------------------------- 12. monitoring: alarms + dashboard
module "monitoring" {
  source                    = "./modules/monitoring"
  name                      = local.name
  environment               = var.environment
  region                    = var.region
  cw_namespace              = local.cw_namespace
  alerts_topic_arn          = module.notifications.alerts_topic_arn
  latency_p99_ms            = var.latency_p99_ms
  alb_arn_suffix            = module.edge.alb_arn_suffix
  target_group_arn_suffixes = module.edge.target_group_arn_suffixes
  cluster_name              = module.services.cluster_name
  service_names             = module.services.service_names
  transactions_stream       = module.streaming.stream_names["transactions"]
  firehose_name             = module.streaming.firehose_name
  gpu_host_enabled          = var.gpu_host_enabled
  gpu_instance_id           = module.gpu_host.instance_id
  log_group_names = {
    stream   = module.services.log_group_names["stream"]
    console  = module.services.log_group_names["console"]
    gpu_host = module.gpu_host.log_group_name
  }
  scoring_url = local.scoring_url
  console_url = module.edge.console_url
}
