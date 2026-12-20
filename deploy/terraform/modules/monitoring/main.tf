# Monitoring: CloudWatch alarms (-> the alerts topic) and the dashboard (NFR-13, MLOPS-02/03/04, item 33).
# Custom metrics (namespace Argus/<environment>):
#   Service=stream   Transactions, Allowed, Reviewed, Blocked, FailOpen, AuthErrors, LabelledFraud, FraudMissed,
#                    StreamLagMs, ApiLatency (raw values: p99 alarms)        <- the stream (Fargate), every 60 s
#   Service=scoring  LiveModel (1 = a scorer is loaded)                       <- the GPU host's refresh, every 5 min
#                    DriftPSIMax, DriftPSI (Feature=<name>)                   <- argus_api.drift on the GPU host, daily

locals {
  alarm_actions = [var.alerts_topic_arn]
  stream_dims   = tomap({ Service = "stream" })
  scoring_dims  = tomap({ Service = "scoring" })
  alb_dims      = tomap({ LoadBalancer = var.alb_arn_suffix })
  # name => description, namespace, metric, statistic, dimensions, period (s), periods, comparison, threshold, missing
  alarms = merge({
    "scoring-unreachable" = { desc = "Transactions decided by the fail-open rule: the Fraud Model API did not answer (FR-API-01)",
    ns = var.cw_namespace, metric = "FailOpen", stat = "Sum", dims = local.stream_dims, period = 300, n = 1, op = "GreaterThanThreshold", threshold = 0, missing = "notBreaching" }
    "scoring-auth" = { desc = "The Fraud Model API rejected the stream's token (401): payments are held for REVIEW until the tokens match",
    ns = var.cw_namespace, metric = "AuthErrors", stat = "Sum", dims = local.stream_dims, period = 300, n = 1, op = "GreaterThanThreshold", threshold = 0, missing = "notBreaching" }
    "no-live-model" = { desc = "The Fraud Model API has no live scorer (no run activated, or it failed to load): every payment is decided fail-open",
    ns = var.cw_namespace, metric = "LiveModel", stat = "Minimum", dims = local.scoring_dims, period = 300, n = 3, op = "LessThanThreshold", threshold = 1, missing = var.gpu_host_enabled ? "breaching" : "notBreaching" }
    "drift" = { desc = "MLOPS-02: a feature's population stability index above 0.2 against the active run's training reference (daily job)",
    ns = var.cw_namespace, metric = "DriftPSIMax", stat = "Maximum", dims = local.scoring_dims, period = 86400, n = 1, op = "GreaterThanThreshold", threshold = 0.2, missing = "notBreaching" }
    "missed-fraud" = { desc = "Labelled fraud approved by the stream (ground truth from the producer)",
    ns = var.cw_namespace, metric = "FraudMissed", stat = "Sum", dims = local.stream_dims, period = 900, n = 1, op = "GreaterThanThreshold", threshold = 5, missing = "notBreaching" }
    "kinesis-lag" = { desc = "The scorer is more than 60 s behind the transactions stream",
      ns = "AWS/Kinesis", metric = "GetRecords.IteratorAgeMilliseconds", stat = "Maximum", period = 300, n = 2, op = "GreaterThanThreshold", threshold = 60000, missing = "notBreaching",
    dims = tomap({ StreamName = var.transactions_stream }) }
    "kinesis-throttled" = { desc = "Writes to the transactions stream are throttled: more traffic than its capacity (festive peak: kinesis_mode = ON_DEMAND or more kinesis_shards)",
      ns = "AWS/Kinesis", metric = "WriteProvisionedThroughputExceeded", stat = "Sum", period = 300, n = 1, op = "GreaterThanThreshold", threshold = 0, missing = "notBreaching",
    dims = tomap({ StreamName = var.transactions_stream }) }
    "alb-5xx" = { desc = "Item 33: server errors (5xx) from the console, MLflow or the stream API behind the load balancer",
    ns = "AWS/ApplicationELB", metric = "HTTPCode_Target_5XX_Count", stat = "Sum", dims = local.alb_dims, period = 300, n = 1, op = "GreaterThanThreshold", threshold = 5, missing = "notBreaching" }
    "alb-elb-5xx" = { desc = "Item 33: the load balancer itself answered 5xx (no healthy target, timeouts)",
    ns = "AWS/ApplicationELB", metric = "HTTPCode_ELB_5XX_Count", stat = "Sum", dims = local.alb_dims, period = 300, n = 1, op = "GreaterThanThreshold", threshold = 5, missing = "notBreaching" }
    }, { for svc in ["stream", "console", "mlflow"] : "unhealthy-${svc}" => {
      desc = "The ${svc} service fails its load-balancer health check", ns = "AWS/ApplicationELB", metric = "UnHealthyHostCount",
      stat = "Maximum", period = 60, n = 5, op = "GreaterThanThreshold", threshold = 0, missing = "notBreaching",
      dims = tomap({ LoadBalancer = var.alb_arn_suffix, TargetGroup = var.target_group_arn_suffixes[svc] })
      } }, { for svc in ["stream", "console", "mlflow"] : "cpu-${svc}" => {
      desc = "The ${svc} task's CPU above 85%", ns = "AWS/ECS", metric = "CPUUtilization", stat = "Average", period = 300, n = 3,
      op   = "GreaterThanThreshold", threshold = 85, missing = "notBreaching", dims = tomap({ ClusterName = var.cluster_name, ServiceName = var.service_names[svc] })
      } }, { for svc in ["stream", "console", "mlflow"] : "memory-${svc}" => {
      desc = "The ${svc} task's memory above 85%", ns = "AWS/ECS", metric = "MemoryUtilization", stat = "Average", period = 300, n = 3,
      op   = "GreaterThanThreshold", threshold = 85, missing = "notBreaching", dims = tomap({ ClusterName = var.cluster_name, ServiceName = var.service_names[svc] })
    } }, var.gpu_host_enabled ? {
    "gpu-host-status" = { desc = "The GPU serving host fails its EC2 status checks (instance or system)",
      ns = "AWS/EC2", metric = "StatusCheckFailed", stat = "Maximum", period = 60, n = 5, op = "GreaterThanThreshold", threshold = 0, missing = "breaching",
    dims = tomap({ InstanceId = var.gpu_instance_id }) }
  } : {})
}

resource "aws_cloudwatch_metric_alarm" "this" {
  for_each            = local.alarms
  alarm_name          = "${var.name}-${each.key}"
  alarm_description   = each.value.desc
  namespace           = each.value.ns
  metric_name         = each.value.metric
  dimensions          = each.value.dims
  statistic           = each.value.stat
  period              = each.value.period
  evaluation_periods  = each.value.n
  threshold           = each.value.threshold
  comparison_operator = each.value.op
  treat_missing_data  = each.value.missing
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

# OBJ-10: p99 of the Fraud Model API as the stream sees it (network included) above the budget, 5 minutes in a row
resource "aws_cloudwatch_metric_alarm" "api_p99" {
  alarm_name          = "${var.name}-api-latency-p99"
  alarm_description   = "Fraud Model API p99 latency above ${var.latency_p99_ms} ms seen from the stream (OBJ-10), 5 minutes"
  namespace           = var.cw_namespace
  metric_name         = "ApiLatency"
  dimensions          = local.stream_dims
  extended_statistic  = "p99"
  period              = 60
  evaluation_periods  = 5
  threshold           = var.latency_p99_ms
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

# MLOPS-04: the BLOCK rate (Blocked / Transactions, hourly) outside the band CloudWatch learns from its own history
# (anomaly detection trains on up to two weeks: the "7-day average" baseline, with the daily pattern). 2 = band width
# in standard deviations. Fires on an attack wave or a bad threshold / model change; needs ~1 day of traffic to learn.
resource "aws_cloudwatch_metric_alarm" "block_rate" {
  alarm_name          = "${var.name}-block-rate-anomaly"
  alarm_description   = "MLOPS-04: BLOCK rate outside its learned band (attack wave, or a bad threshold / model change)"
  comparison_operator = "GreaterThanUpperThreshold"
  evaluation_periods  = 2
  threshold_metric_id = "band"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
  metric_query {
    id          = "band"
    expression  = "ANOMALY_DETECTION_BAND(rate, 2)"
    label       = "BLOCK rate (expected)"
    return_data = true
  }
  metric_query {
    id          = "rate"
    expression  = "IF(tx > 0, blocked / tx, 0)"
    label       = "BLOCK rate"
    return_data = true
  }
  metric_query {
    id = "blocked"
    metric {
      namespace   = var.cw_namespace
      metric_name = "Blocked"
      dimensions  = local.stream_dims
      period      = 3600
      stat        = "Sum"
    }
  }
  metric_query {
    id = "tx"
    metric {
      namespace   = var.cw_namespace
      metric_name = "Transactions"
      dimensions  = local.stream_dims
      period      = 3600
      stat        = "Sum"
    }
  }
}

locals {
  m  = var.cw_namespace
  tx = var.transactions_stream
}

resource "aws_cloudwatch_dashboard" "this" {
  dashboard_name = var.name
  dashboard_body = jsonencode({ widgets = [
    { type = "text", x = 0, y = 0, width = 24, height = 2, properties = {
    markdown = "# ARGUS ${var.environment}\nKinesis → stream (Fargate) → Fraud Model API on the GPU host (${var.scoring_url == "" ? "off" : var.scoring_url}) → decision → action → decisions stream → S3 audit · console: ${var.console_url}" } },
    { type = "metric", x = 0, y = 2, width = 8, height = 6, properties = {
      title = "Transactions and decisions / min", region = var.region, stat = "Sum", period = 60, view = "timeSeries",
    metrics = [for n in ["Transactions", "Allowed", "Reviewed", "Blocked", "FailOpen", "AuthErrors"] : [local.m, n, "Service", "stream"]] } },
    { type = "metric", x = 8, y = 2, width = 8, height = 6, properties = {
      title   = "Fraud Model API latency (ms, as seen by the stream)", region = var.region, period = 60, view = "timeSeries",
      metrics = [for s in ["p50", "p95", "p99"] : [local.m, "ApiLatency", "Service", "stream", { stat = s }]],
    annotations = { horizontal = [{ label = "OBJ-10 ${var.latency_p99_ms} ms", value = var.latency_p99_ms }] } } },
    { type = "metric", x = 16, y = 2, width = 8, height = 6, properties = {
      title = "Live model (1 = serving) and drift PSI (max)", region = var.region, period = 300, view = "timeSeries",
      metrics = [[local.m, "LiveModel", "Service", "scoring", { stat = "Minimum" }],
      [local.m, "DriftPSIMax", "Service", "scoring", { stat = "Maximum", period = 86400, yAxis = "right" }]],
    annotations = { horizontal = [{ label = "PSI 0.2", value = 0.2, yAxis = "right" }] } } },
    { type = "metric", x = 0, y = 8, width = 8, height = 6, properties = {
      title = "Kinesis in / scorer lag (ms) / missed fraud", region = var.region, period = 60, view = "timeSeries",
      metrics = [["AWS/Kinesis", "IncomingRecords", "StreamName", local.tx, { stat = "Sum" }],
        ["AWS/Kinesis", "GetRecords.IteratorAgeMilliseconds", "StreamName", local.tx, { stat = "Maximum" }],
    [local.m, "FraudMissed", "Service", "stream", { stat = "Sum" }]] } },
    { type = "metric", x = 8, y = 8, width = 8, height = 6, properties = {
      title = "Load balancer: requests and 5xx", region = var.region, period = 300, stat = "Sum", view = "timeSeries",
      metrics = [["AWS/ApplicationELB", "RequestCount", "LoadBalancer", var.alb_arn_suffix],
        ["AWS/ApplicationELB", "HTTPCode_Target_5XX_Count", "LoadBalancer", var.alb_arn_suffix],
    ["AWS/ApplicationELB", "HTTPCode_ELB_5XX_Count", "LoadBalancer", var.alb_arn_suffix]] } },
    { type = "metric", x = 16, y = 8, width = 8, height = 6, properties = {
      title = "Fargate CPU % by service", region = var.region, period = 300, stat = "Average", view = "timeSeries",
    metrics = [for s in ["stream", "console", "mlflow"] : ["AWS/ECS", "CPUUtilization", "ClusterName", var.cluster_name, "ServiceName", var.service_names[s]]] } },
    { type = "metric", x = 0, y = 14, width = 8, height = 6, properties = {
      title = "Audit archive (Firehose → S3)", region = var.region, view = "timeSeries", period = 300, stat = "Sum",
      metrics = [["AWS/Firehose", "DeliveryToS3.Records", "DeliveryStreamName", var.firehose_name],
    ["AWS/Firehose", "IncomingRecords", "DeliveryStreamName", var.firehose_name]] } },
    { type = "log", x = 8, y = 14, width = 16, height = 6, properties = {
      title = "Warnings and errors (stream, console, GPU host)", region = var.region, view = "table",
    query = "SOURCE '${var.log_group_names.stream}' | SOURCE '${var.log_group_names.console}' | SOURCE '${var.log_group_names.gpu_host}' | fields @timestamp, @logStream, @message | filter @message like /(?i)(error|exception|traceback)/ | sort @timestamp desc | limit 50" } },
  ] })
}
