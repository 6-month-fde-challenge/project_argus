# Notifications (SNS):
#   <name>-alerts         alarms, the weekly report, the registrar and the retrain reaper -> e-mail (alert_email)
#   <name>-fraud-actions  every BLOCK action of the stream: the downstream hook (subscribe a Lambda, a webhook, a queue)

resource "aws_sns_topic" "alerts" { # the stack's key: its policy lets CloudWatch alarms publish (storage module)
  name              = "${var.name}-alerts"
  kms_master_key_id = var.kms_key_arn
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# The downstream hook: every BLOCK action is published here (subscribe a Lambda, a webhook, a queue, ...).
resource "aws_sns_topic" "actions" {
  name              = "${var.name}-fraud-actions"
  kms_master_key_id = "alias/aws/sns"
}
