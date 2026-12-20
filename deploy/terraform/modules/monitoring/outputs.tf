output "dashboard_name" { value = aws_cloudwatch_dashboard.this.dashboard_name }
output "alarm_names" { value = concat([for a in aws_cloudwatch_metric_alarm.this : a.alarm_name], [aws_cloudwatch_metric_alarm.api_p99.alarm_name, aws_cloudwatch_metric_alarm.block_rate.alarm_name]) }
