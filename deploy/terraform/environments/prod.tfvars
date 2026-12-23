# Production on AWS (ap-south-1): the settings reviewed in git. `ops.py plan` / `deploy` / CI pass this file
# (-var-file=environments/prod.tfvars); the state lives at s3://<project>-tfstate-<account>-<region>/argus/prod/.
# Not here, on purpose: secrets (Secrets Manager), and per-person values - allowed_cidrs (ops.py: your public IP, or
# TF_VAR_allowed_cidrs) and alert_email (TF_VAR_alert_email in .env / the ALERT_EMAIL repository variable).
# Every other variable keeps its default in variables.tf; a TF_VAR_<name> still overrides a value for one run.

environment = "prod"

# ---------------------------------------------------------------- data protection
# false while the stack is being tried out (ops.py down removes everything, data included). For the bank's real
# production set it to true: deletion protection, backups, final snapshot, restorable secrets (variables.tf).
protect_data         = false
audit_lock_mode      = "GOVERNANCE" # COMPLIANCE with protect_data: nobody can delete a decision before its retention ends
audit_lock_days      = 1            # 1827 (5 years, NFR-11) in the bank's production
audit_retention_days = 1827         # NFR-11: decisions kept 5 years
db_multi_az          = false        # true in the bank's production: a standby database in the second AZ

# ---------------------------------------------------------------- serving
gpu_host_enabled = true
# the first in stock, in either zone (an instant EC2 Fleet): the L4 of the Capacity Plan, then A10G, then L40S (dearer)
gpu_instance_types = ["g6.xlarge", "g5.xlarge", "g6e.xlarge"]
gpu_spot           = false # on-demand: payments never fall back to fail-open because AWS took the host back
serving_config     = "configs/prod.yaml"

# ---------------------------------------------------------------- network and access
nat_mode     = "none" # cheapest; "instance" (~USD 3/month) or "gateway" moves the tasks and the GPU host to private subnets
enable_login = true   # Cognito (password + MFA) in front of every page
waf_enabled  = true   # AWS managed rules + a per-IP rate limit in front of the load balancer

# ---------------------------------------------------------------- capacity (README 16b: festive peak)
kinesis_mode   = "PROVISIONED"
kinesis_shards = 1 # 3+ (or kinesis_mode = "ON_DEMAND") before a festive season

# ---------------------------------------------------------------- operations
retrain_enabled       = false # the monthly / quarterly retrain on Hyperstack starts by hand until switched on
weekly_report_enabled = true
log_retention_days    = 14
