# The only public entry point (F7): an Application Load Balancer, HTTPS only (80 redirects), reachable from
# allowed_cidrs, with the Cognito login (password + MFA) in front of every path when enable_login is on.
#   /             admin console (frontend nginx -> platform API)
#   /mlflow/*     MLflow UI + REST API
#   /live/*       the stream's analytics API (the console proxies it too)
# Certificate: certificate_arn for domain_name, else a self-signed one for the load balancer's own name (generated
# here; the browser warns once). Cognito needs HTTPS for its callback, so there is never a plain-HTTP console.

resource "aws_lb" "this" {
  name                       = local.name
  subnets                    = aws_subnet.public[*].id
  security_groups            = [aws_security_group.alb.id]
  idle_timeout               = 300 # server-sent events (live training / stream pages)
  drop_invalid_header_fields = true
}

locals {
  targets = {
    console = { port = 80, health = "/", matcher = "200" }
    stream  = { port = 8003, health = "/live/health", matcher = "200" }
    mlflow  = { port = 5000, health = "/mlflow/", matcher = "200-399" }
  }
  self_signed = var.certificate_arn == ""
}

resource "aws_lb_target_group" "this" {
  for_each             = local.targets
  name                 = "${local.name}-${each.key}"
  port                 = each.value.port
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = aws_vpc.this.id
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
  name                     = local.name
  deletion_protection      = "INACTIVE" # `ops.py down` removes it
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
  domain       = "${local.name}-${random_id.cognito_domain.hex}" # hosted sign-in page: unique per region
  user_pool_id = aws_cognito_user_pool.this.id
}

resource "aws_cognito_user_pool_client" "alb" {
  name                                 = "${local.name}-alb"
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
