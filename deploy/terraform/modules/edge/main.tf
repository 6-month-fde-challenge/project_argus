# The only public entry point (F7): an Application Load Balancer, HTTPS only (80 redirects), reachable from
# allowed_cidrs, with the Cognito login (password + MFA) in front of every path when enable_login is on.
#   /             admin console (frontend nginx -> platform API)
#   /mlflow/*     MLflow UI + REST API
#   /live/*       the stream's analytics API (the console proxies it too)
# Certificate: certificate_arn for domain_name, else a self-signed one for the load balancer's own name (generated
# here; the browser warns once). Cognito needs HTTPS for its callback, so there is never a plain-HTTP console.
# In front of it all: a WAF (AWS managed rules: common exploits, known bad inputs, IP reputation; a per-IP rate limit).
# Every request is logged to the logs bucket (alb/). TLS ends here: inside the VPC the services speak HTTP.

resource "aws_lb" "this" {
  #checkov:skip=CKV_AWS_150:deletion protection follows protect_data (per environment, below)
  #checkov:skip=CKV2_AWS_76:the WAF below runs AWSManagedRulesKnownBadInputsRuleSet (Log4j); Checkov cannot read the dynamic rule block
  name                       = var.name
  subnets                    = var.public_subnet_ids
  security_groups            = [var.security_group_id]
  idle_timeout               = 300 # server-sent events (live training / stream pages)
  drop_invalid_header_fields = true
  enable_deletion_protection = var.protect_data
  access_logs {
    enabled = true
    bucket  = var.access_logs_bucket
    prefix  = "alb"
  }
  depends_on = [terraform_data.logs_bucket_ready]
}

# the logs bucket's policy must let the load balancer write before access logging is switched on
resource "terraform_data" "logs_bucket_ready" {
  input = var.access_logs_bucket_ready
}

locals {
  targets = {
    console = { port = 80, health = "/", matcher = "200" }
    stream  = { port = 8003, health = "/live/health", matcher = "200" }
    mlflow  = { port = 5000, health = "/mlflow/", matcher = "200-399" }
  }
  self_signed  = var.certificate_arn == ""
  console_host = var.domain_name != "" ? var.domain_name : aws_lb.this.dns_name
}

resource "aws_lb_target_group" "this" {
  #checkov:skip=CKV_AWS_378:TLS ends at the load balancer; the tasks behind it are reachable only from it (security groups)
  for_each             = local.targets
  name                 = "${var.name}-${each.key}"
  port                 = each.value.port
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 10
  health_check {
    path     = each.value.health
    matcher  = each.value.matcher
    interval = 30
  }
}

resource "tls_private_key" "alb" {
  count     = local.self_signed ? 1 : 0
  algorithm = "RSA"
  rsa_bits  = 2048
}

resource "tls_self_signed_cert" "alb" {
  count                 = local.self_signed ? 1 : 0
  private_key_pem       = tls_private_key.alb[0].private_key_pem
  validity_period_hours = 24 * 365
  allowed_uses          = ["key_encipherment", "digital_signature", "server_auth"]
  dns_names             = [aws_lb.this.dns_name]
  subject {
    common_name  = aws_lb.this.dns_name
    organization = "ARGUS ${var.environment} (self-signed)"
  }
}

resource "aws_acm_certificate" "self_signed" {
  count            = local.self_signed ? 1 : 0
  private_key      = tls_private_key.alb[0].private_key_pem
  certificate_body = tls_self_signed_cert.alb[0].cert_pem
  lifecycle { create_before_destroy = true } # a renewed certificate is in place before the old one goes
}

locals {
  certificate = local.self_signed ? aws_acm_certificate.self_signed[0].arn : var.certificate_arn
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.this.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = local.certificate

  dynamic "default_action" {
    for_each = var.enable_login ? [1] : []
    content {
      type  = "authenticate-cognito"
      order = 1
      authenticate_cognito {
        user_pool_arn              = aws_cognito_user_pool.this.arn
        user_pool_client_id        = aws_cognito_user_pool_client.alb.id
        user_pool_domain           = aws_cognito_user_pool_domain.this.domain
        session_timeout            = 28800 # 8 h, then sign in again
        on_unauthenticated_request = "authenticate"
        scope                      = "openid email profile"
      }
    }
  }
  default_action {
    type             = "forward"
    order            = var.enable_login ? 2 : 1
    target_group_arn = aws_lb_target_group.this["console"].arn
  }
}

resource "aws_lb_listener_rule" "path" {
  for_each     = { mlflow = { prio = 10, paths = ["/mlflow", "/mlflow/*"] }, stream = { prio = 20, paths = ["/live/*"] } }
  listener_arn = aws_lb_listener.https.arn
  priority     = each.value.prio
  condition {
    path_pattern { values = each.value.paths }
  }
  dynamic "action" {
    for_each = var.enable_login ? [1] : []
    content {
      type  = "authenticate-cognito"
      order = 1
      authenticate_cognito {
        user_pool_arn              = aws_cognito_user_pool.this.arn
        user_pool_client_id        = aws_cognito_user_pool_client.alb.id
        user_pool_domain           = aws_cognito_user_pool_domain.this.domain
        session_timeout            = 28800
        on_unauthenticated_request = "authenticate"
      }
    }
  }
  action {
    type             = "forward"
    order            = var.enable_login ? 2 : 1
    target_group_arn = aws_lb_target_group.this[each.key].arn
  }
}

# ---------------------------------------------------------------- Cognito: who may sign in (F7, NFR-09)
# Admin-created users only (no self sign-up), password + TOTP MFA, groups = roles the platform checks:
#   analyst (thresholds / rules drafts), approver (product owner: approves, hard rules), support (decision lookup),
#   mlops (training, models, rollback). `python deploy/ops.py user add <email> <group>` creates one.
resource "aws_cognito_user_pool" "this" {
  name                     = var.name
  deletion_protection      = var.protect_data ? "ACTIVE" : "INACTIVE" # INACTIVE: `ops.py down` removes it
  mfa_configuration        = "ON"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  software_token_mfa_configuration { enabled = true }
  admin_create_user_config { allow_admin_create_user_only = true }
  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 3
  }
  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }
}

resource "aws_cognito_user_group" "this" {
  for_each     = { analyst = "Drafts thresholds and rules", approver = "Product owner: approves changes, edits hard rules", support = "Looks up decisions", mlops = "Training, models, rollback" }
  name         = each.key
  description  = each.value
  user_pool_id = aws_cognito_user_pool.this.id
}

resource "random_id" "cognito_domain" {
  byte_length = 4
}

resource "aws_cognito_user_pool_domain" "this" {
  domain       = "${var.name}-${random_id.cognito_domain.hex}" # hosted sign-in page: unique per region
  user_pool_id = aws_cognito_user_pool.this.id
}

resource "aws_cognito_user_pool_client" "alb" {
  name                                 = "${var.name}-alb"
  user_pool_id                         = aws_cognito_user_pool.this.id
  generate_secret                      = true # the load balancer is a confidential client
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = ["https://${local.console_host}/oauth2/idpresponse"]
  logout_urls                          = ["https://${local.console_host}/"]
  access_token_validity                = 60
  id_token_validity                    = 60
  refresh_token_validity               = 1
  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }
  prevent_user_existence_errors = "ENABLED"
}

# ---------------------------------------------------------------- WAF in front of the load balancer
resource "aws_wafv2_web_acl" "this" {
  #checkov:skip=CKV_AWS_192:AWSManagedRulesKnownBadInputsRuleSet (Log4j) is in the dynamic rule block, which Checkov cannot read
  count       = var.waf_enabled ? 1 : 0
  name        = var.name
  description = "ARGUS console, MLflow and stream API: AWS managed rules and a per-IP rate limit"
  scope       = "REGIONAL"
  default_action {
    allow {}
  }
  dynamic "rule" {
    for_each = {
      AWSManagedRulesCommonRuleSet          = 10 # common exploits (OWASP top 10)
      AWSManagedRulesKnownBadInputsRuleSet  = 20 # e.g. Log4j, bad request patterns
      AWSManagedRulesAmazonIpReputationList = 30 # sources AWS sees attacking
    }
    content {
      name     = rule.key
      priority = rule.value
      override_action {
        none {}
      }
      statement {
        managed_rule_group_statement {
          name        = rule.key
          vendor_name = "AWS"
          # the console posts larger JSON (rule drafts, approvals) than the common rule set's 8 KB body limit: counted, not blocked
          dynamic "rule_action_override" {
            for_each = rule.key == "AWSManagedRulesCommonRuleSet" ? ["SizeRestrictions_BODY"] : []
            content {
              name = rule_action_override.value
              action_to_use {
                count {}
              }
            }
          }
        }
      }
      visibility_config {
        cloudwatch_metrics_enabled = true
        metric_name                = "${var.name}-${rule.key}"
        sampled_requests_enabled   = true
      }
    }
  }
  rule {
    name     = "rate-limit"
    priority = 40
    action {
      block {}
    }
    statement {
      rate_based_statement {
        limit              = var.waf_rate_limit
        aggregate_key_type = "IP"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${var.name}-rate-limit"
      sampled_requests_enabled   = true
    }
  }
  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = var.name
    sampled_requests_enabled   = true
  }
}

# every blocked or counted request is logged (allowed ones are in the load balancer's access logs); the name must
# start with aws-waf-logs-
resource "aws_cloudwatch_log_group" "waf" {
  #checkov:skip=CKV_AWS_338:retention is log_retention_days per environment (cost)
  count             = var.waf_enabled ? 1 : 0
  name              = "aws-waf-logs-${var.name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}

resource "aws_wafv2_web_acl_logging_configuration" "this" {
  count                   = var.waf_enabled ? 1 : 0
  resource_arn            = aws_wafv2_web_acl.this[0].arn
  log_destination_configs = [aws_cloudwatch_log_group.waf[0].arn]
  redacted_fields {
    single_header { name = "authorization" } # never a session or token in a log
  }
  redacted_fields {
    single_header { name = "cookie" }
  }
  logging_filter {
    default_behavior = "DROP"
    filter {
      behavior    = "KEEP"
      requirement = "MEETS_ANY"
      condition {
        action_condition { action = "BLOCK" }
      }
      condition {
        action_condition { action = "COUNT" }
      }
    }
  }
}

resource "aws_wafv2_web_acl_association" "this" {
  count        = var.waf_enabled ? 1 : 0
  resource_arn = aws_lb.this.arn
  web_acl_arn  = aws_wafv2_web_acl.this[0].arn
}
