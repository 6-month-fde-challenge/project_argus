# ---------------------------------------------------------------- the stack
variable "region" {
  description = "CRD: no payment data, prompts or weights leave VKPayments' AWS account in ap-south-1 (Mumbai)"
  type        = string
  default     = "ap-south-1"
}

variable "project" {
  description = "Prefix of every resource name; the CI role may only manage IAM named <project>-*"
  type        = string
  default     = "argus"
}

variable "environment" {
  description = "prod (AWS, environments/prod.tfvars) or local (the Floci rehearsal, environments/local.tfvars): part of every name and of the state key"
  type        = string
  default     = "prod"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,15}$", var.environment))
    error_message = "environment: lower-case letters, digits and '-', 2-16 characters (it is part of every resource name)."
  }
}

variable "protect_data" {
  description = <<-EOT
    false (default): `ops.py down` removes everything, data included (the cheapest way to try the stack).
    true (a bank's production): the database gets deletion protection, 7 days of backups and a final snapshot; the
    load balancer and the Cognito user pool refuse a destroy; buckets and image registries are kept while they hold
    data; secrets stay restorable for 7 days and the KMS key 30 days. Turn it off deliberately before a teardown.
  EOT
  type        = bool
  default     = false
}

variable "vpc_cidr" {
  description = "Own VPC, shared with nothing (no peering)"
  type        = string
  default     = "10.50.0.0/16"
}

variable "image_tag" {
  description = "Tag of the stream / platform / frontend / mlflow images in ECR (ops.py and CI pass the git SHA)"
  type        = string
  default     = "latest"
}

variable "nat_mode" {
  description = <<-EOT
    none (default, cheapest): Fargate tasks and the GPU host sit in public subnets with a public IP for their outbound
    calls, and security groups that accept nothing from the internet (only the load balancer and each other).
    instance: one t4g.nano NAT instance (~USD 3/month); gateway: a managed NAT gateway (~USD 40/month + per GB).
    With a NAT the tasks and the GPU host move to private subnets.
  EOT
  type        = string
  default     = "none"
  validation {
    condition     = contains(["none", "instance", "gateway"], var.nat_mode)
    error_message = "nat_mode must be none, instance or gateway."
  }
}

# ---------------------------------------------------------------- access: load balancer, login
variable "allowed_cidrs" {
  description = "Who may reach the admin console's load balancer (ops.py sets: this machine's public IP). The Cognito login protects it on top."
  type        = list(string)
  # no default: an open load balancer must be a deliberate choice (["0.0.0.0/0"]), never what an unset variable falls back to
  validation {
    condition     = length(var.allowed_cidrs) > 0 && alltrue([for c in var.allowed_cidrs : can(cidrhost(c, 0))])
    error_message = "allowed_cidrs needs at least one valid CIDR, e.g. [\"203.0.113.7/32\"] (ops.py fills it in)."
  }
}

variable "domain_name" {
  description = "Optional: the console's DNS name (e.g. argus.example.com) with certificate_arn. '' = the load balancer's own name with a self-signed certificate (the browser warns once)."
  type        = string
  default     = ""
}

variable "certificate_arn" {
  description = "Optional ACM certificate for domain_name. '' = a self-signed certificate is generated for the load balancer's name"
  type        = string
  default     = ""
}

variable "waf_enabled" {
  description = "A WAF in front of the load balancer: AWS managed rules (common exploits, known bad inputs, IP reputation) and a per-IP rate limit (~USD 8/month)"
  type        = bool
  default     = true
}

variable "waf_rate_limit" {
  description = "Requests per 5 minutes from one IP address before the WAF blocks it for a while"
  type        = number
  default     = 2000
  validation {
    condition     = var.waf_rate_limit >= 100
    error_message = "waf_rate_limit: at least 100 (AWS's minimum for a rate-based rule)."
  }
}

variable "enable_login" {
  description = "Cognito login (password + MFA) in front of every page of the console, MLflow and the stream API (F7)"
  type        = bool
  default     = true
}

# ---------------------------------------------------------------- the GPU serving host (Fraud Model API, vLLM, Redis)
variable "gpu_host_enabled" {
  description = "The GPU serving host (gpu_instance_types). false = no GPU cost (the stream then decides by the fail-open rule)"
  type        = bool
  default     = true
}

variable "gpu_instance_types" {
  description = "The serving GPUs in order of preference: the host is the first AWS has in stock, in either zone (an instant EC2 Fleet, gpu_host module). Default g6.xlarge (1x NVIDIA L4 24 GB, native FP8, the Capacity Plan's serving GPU), then g5.xlarge (A10G 24 GB), then g6e.xlarge (L40S 48 GB, dearer). All three are 4 vCPU (one G/VT quota of 4 covers any of them). Any family with an Ampere-or-newer NVIDIA GPU serves the FP8 scorer and the AWQ explainer (g5, g6, g6e, p4d A100, p5 H100); the vLLM shares (gpu_serving) must fit the smallest"
  type        = list(string)
  default     = ["g6.xlarge", "g5.xlarge", "g6e.xlarge"]
  validation {
    # FP8 (W8A8, weight-only on Ampere) and AWQ kernels in vLLM need compute capability >= 8.0: g4dn (T4) cannot serve
    condition     = length(var.gpu_instance_types) > 0 && alltrue([for t in var.gpu_instance_types : can(regex("^(g5|g6|g6e|g6f|gr6|gr6f|g7e|p4d|p4de|p5|p5e|p5en|p6-b200|p6e-gb200)\\.", t))])
    error_message = "gpu_instance_types: one or more NVIDIA Ampere-or-newer GPU instances (g5, g6, g6e, g6f, gr6, g7e, p4d, p4de, p5, p5e, p5en, p6); FP8 / AWQ serving needs compute capability >= 8.0. Add a newer family here when AWS offers one."
  }
}

variable "gpu_instance_type" {
  description = "Pin the GPU host to this one type instead of the list gpu_instance_types ('' = the list). TF_VAR_gpu_instance_type=g5.xlarge"
  type        = string
  default     = ""
  validation {
    condition     = var.gpu_instance_type == "" || can(regex("^(g5|g6|g6e|g6f|gr6|gr6f|g7e|p4d|p4de|p5|p5e|p5en|p6-b200|p6e-gb200)\\.", var.gpu_instance_type))
    error_message = "gpu_instance_type: '' (use gpu_instance_types) or an NVIDIA Ampere-or-newer GPU instance (see gpu_instance_types)."
  }
}

variable "gpu_zone_index" {
  description = "Pin the GPU host to one of the stack's two availability zones: 0 = the first (ap-south-1a), 1 = the second (ap-south-1b). null (default) = either: AWS places it wherever a listed type is in stock. Nothing on the host is tied to a zone"
  type        = number
  default     = null
  validation {
    condition     = var.gpu_zone_index == null ? true : contains([0, 1], var.gpu_zone_index)
    error_message = "gpu_zone_index: unset (either zone), 0 or 1 (the stack spans the region's first two availability zones)."
  }
}

variable "gpu_serving" {
  description = "vLLM on the GPU host: the GPU memory share of each server (scorer + explainer at most 0.9 together) and their sequence limits. The defaults fit the 24 GB L4; on a bigger GPU the same shares give more KV cache. The console's Settings page (VLLM_*_GPU_UTIL) can still override a share on the host"
  type = object({
    scorer_gpu_util    = optional(number, 0.25)
    explainer_gpu_util = optional(number, 0.45)
    scorer_max_seqs    = optional(number, 64)   # LLD 6.3: micro-batches of up to 64
    scorer_max_len     = optional(number, 1024) # CRD FR-FE-05: the 1,024-token prompt cap (base.yaml max_length)
    explainer_max_len  = optional(number, 2048)
  })
  default = {}
  validation {
    condition     = var.gpu_serving.scorer_gpu_util > 0 && var.gpu_serving.explainer_gpu_util > 0 && var.gpu_serving.scorer_gpu_util + var.gpu_serving.explainer_gpu_util <= 0.9
    error_message = "gpu_serving: each share above 0, scorer_gpu_util + explainer_gpu_util at most 0.9 (CUDA and the API need the rest)."
  }
}

variable "gpu_spot" {
  description = "Run the GPU host on Spot (often 60-70% cheaper, but AWS may reclaim it: payments then fall back to fail-open)"
  type        = bool
  default     = false
}

variable "gpu_ami_id" {
  description = "'' = the latest AWS Deep Learning Base OSS Nvidia Driver GPU AMI (Amazon Linux 2023): driver, Docker, NVIDIA container toolkit"
  type        = string
  default     = ""
}

variable "gpu_root_gb" {
  description = "Root disk: the training + scoring images (~15 GB), vLLM (~10 GB), the models of every registered run"
  type        = number
  default     = 150
}

variable "vllm_image" {
  description = "vLLM OpenAI-compatible server image (scorer FP8 and explainer AWQ)"
  type        = string
  default     = "vllm/vllm-openai:v0.33.0"
}

variable "serving_config" {
  description = "The scoring API's profile on AWS: production only (configs/prod.yaml: 250 ms, candidates only)"
  type        = string
  default     = "configs/prod.yaml"
  validation {
    condition     = var.serving_config == "configs/prod.yaml"
    error_message = "AWS serves live traffic: the scoring API runs the production setup (configs/prod.yaml) only."
  }
}

variable "scoring_url_override" {
  description = "Rehearsal / testing only: another Fraud Model API URL for the stream and the console ('' = the GPU host)"
  type        = string
  default     = ""
}

variable "scoring_timeout_s" {
  description = "Stream client timeout per scoring call (CRD: the caller gives up at 300 ms); past it the fail-open rule decides"
  type        = number
  default     = 0.3
}

variable "scoring_deadline_ms" {
  description = "X-Request-Deadline-Ms sent with every call (LLD 6.3); 0 = the API's own budget"
  type        = number
  default     = 0
}

# ---------------------------------------------------------------- traffic (the stream simulates VKPayments' Payment API)
variable "events_per_sec" {
  description = "Default traffic rate (changeable live on the UI's Live stream page)"
  type        = number
  default     = 2
}

variable "fraud_rate" {
  type    = number
  default = 0.04
}

variable "producer_source" {
  description = "synthetic | holdout | mix (holdout replays the labelled Jan-Feb 2026 split from the data bucket)"
  type        = string
  default     = "mix"
  validation {
    condition     = contains(["synthetic", "holdout", "mix"], var.producer_source)
    error_message = "producer_source must be synthetic, holdout or mix."
  }
}

# ---------------------------------------------------------------- capacity (festive peak: README section 16b)
variable "kinesis_mode" {
  description = "PROVISIONED (kinesis_shards shards per stream) or ON_DEMAND (AWS scales the streams with the traffic: festive peaks)"
  type        = string
  default     = "PROVISIONED"
  validation {
    condition     = contains(["PROVISIONED", "ON_DEMAND"], var.kinesis_mode)
    error_message = "kinesis_mode: PROVISIONED or ON_DEMAND."
  }
}

variable "kinesis_shards" {
  description = "Shards per stream in PROVISIONED mode (each 1,000 records/s or 1 MB/s in): 1 for test traffic, 3+ for the 2,800 TPS peak"
  type        = number
  default     = 1
  validation {
    condition     = var.kinesis_shards >= 1 && var.kinesis_shards <= 64
    error_message = "kinesis_shards: 1 to 64."
  }
}

variable "stream_batch_size" {
  description = "Transactions the stream scorer reads and scores per batch (larger: more throughput, a little more latency per payment)"
  type        = number
  default     = 32
  validation {
    condition     = var.stream_batch_size >= 1 && var.stream_batch_size <= 500
    error_message = "stream_batch_size: 1 to 500 (a Kinesis PutRecords call takes at most 500)."
  }
}

# ---------------------------------------------------------------- Fargate sizes (vCPU units / MiB)
variable "stream_cpu" {
  type    = number
  default = 512
}
variable "stream_memory" {
  type    = number
  default = 1024
}
variable "console_cpu" {
  type    = number
  default = 512
}
variable "console_memory" {
  type    = number
  default = 1024
}
variable "mlflow_cpu" {
  type    = number
  default = 512
}
variable "mlflow_memory" {
  type    = number
  default = 1024
}
variable "mlflow_workers" {
  description = "MLflow web workers (about 200 MB each; MLflow's default of 4 does not fit mlflow_memory = 1024)"
  type        = number
  default     = 2
}

variable "fargate_spot" {
  description = "Console and MLflow on Fargate Spot (~70% cheaper; a reclaimed task restarts). The stream stays on-demand."
  type        = bool
  default     = true
}

# ---------------------------------------------------------------- MLflow database
variable "db_instance_class" {
  description = "RDS PostgreSQL (MLflow's registry and the dataset's 14 tables): the smallest class is plenty"
  type        = string
  default     = "db.t4g.micro"
}

variable "db_multi_az" {
  description = "A standby database in the second AZ (automatic failover; twice the database cost)"
  type        = bool
  default     = false
}

# ---------------------------------------------------------------- retraining on Hyperstack (F4)
variable "retrain_enabled" {
  description = "Monthly refresh + quarterly full retrain on Hyperstack (EventBridge Scheduler -> Lambda -> Hyperstack API). Off: start runs by hand"
  type        = bool
  default     = false
}

variable "retrain_monthly_cron" {
  description = "Monthly refresh, UTC (default: 1st of the month 20:30 UTC = 02:00 IST)"
  type        = string
  default     = "cron(30 20 1 * ? *)"
}

variable "retrain_quarterly_cron" {
  description = "Quarterly full retrain, UTC (Jan / Apr / Jul / Oct, 2nd of the month 20:30 UTC)"
  type        = string
  default     = "cron(30 20 2 1,4,7,10 ? *)"
}

variable "retrain_profile" {
  description = "Training profile of scheduled runs (prod = configs/prod.yaml)"
  type        = string
  default     = "prod"
}

variable "training_max_hours" {
  description = "Overrun guard: a training VM older than this is deleted and an alarm e-mail is sent"
  type        = number
  default     = 30
}

variable "hyperstack" {
  description = "Hyperstack settings for scheduled runs (the API key itself goes to Secrets Manager via `ops.py secrets`, never here)"
  type = object({
    region = optional(string, "CANADA-1")
    flavor = optional(string, "n3-A100x1")
    # the machine sizes the console may choose (the default flavor is always allowed): any GPU of >= 48 GB (the
    # prod profile sizes its batches for it: training/configs/gpu); more than one GPU trains the
    # ladder's independent stages at once (training/argus_ft/schedule.py). Names: python deploy/hyperstack/hs.py list --flavors
    flavors     = optional(list(string), ["n3-A100x1", "n3-A100x2", "n3-A100x4", "n3-H100x1", "n3-L40x1"])
    image       = optional(string, "Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker")
    environment = optional(string, "argus")
    keypair     = optional(string, "argus-operator")
  })
  default = {}
}

variable "laptop_vm_grace_hours" {
  description = "The reaper deletes a VM started from an operator's machine (hs.py) this long after its run reached S3 or failed, if that machine has not deleted it itself"
  type        = number
  default     = 2
  validation {
    condition     = var.laptop_vm_grace_hours >= 1
    error_message = "laptop_vm_grace_hours: at least 1 (the machine needs time to download the run)."
  }
}

# ---------------------------------------------------------------- monitoring, audit
variable "latency_p99_ms" {
  description = "OBJ-10: alarm when the Fraud Model API p99 latency seen by the stream stays above this for 5 minutes"
  type        = number
  default     = 250
}

variable "alert_email" {
  description = "Optional e-mail for alarms and the weekly report (confirm the SNS subscription mail)"
  type        = string
  default     = ""
}

variable "log_retention_days" {
  type    = number
  default = 14
}

variable "audit_retention_days" {
  description = "Decisions kept in S3 (NFR-11: 5 years = 1827). Glacier Instant Retrieval after 90 days."
  type        = number
  default     = 1827
}

variable "audit_lock_mode" {
  description = "S3 Object Lock on the audit archive. GOVERNANCE (default): `ops.py down` can still delete it. COMPLIANCE: nobody can, not even root, until the retention ends - production only"
  type        = string
  default     = "GOVERNANCE"
  validation {
    condition     = contains(["GOVERNANCE", "COMPLIANCE"], var.audit_lock_mode)
    error_message = "audit_lock_mode must be GOVERNANCE or COMPLIANCE."
  }
}

variable "audit_lock_days" {
  description = "Object Lock retention per decision file. 1 for test deployments; 1827 (5 years, NFR-11) with COMPLIANCE in production"
  type        = number
  default     = 1
}

variable "weekly_report_enabled" {
  description = "MLOPS-03: a weekly performance report (S3 + e-mail), Mondays 03:30 UTC"
  type        = bool
  default     = true
}

variable "aws_cli_image" {
  description = "The AWS CLI image of the console's outputs-sync sidecar (pinned)"
  type        = string
  default     = "public.ecr.aws/aws-cli/aws-cli:2.27.50"
}

variable "drift_time" {
  description = "MLOPS-02: when the GPU host runs the daily drift (PSI) job, UTC HH:MM (default 00:30 UTC = 06:00 IST)"
  type        = string
  default     = "00:30"
  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.drift_time))
    error_message = "drift_time is HH:MM (UTC)."
  }
}
