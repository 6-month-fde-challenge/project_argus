"""Weekly performance report (MLOPS-03): the last 7 days of the live system, from CloudWatch.

EventBridge Scheduler (weekly) -> this function -> s3://<model bucket>/reports/weekly/<date>.md and .json, and the
Markdown by e-mail (SNS). Figures: transactions and decisions (ALLOW / REVIEW / BLOCK) per day, BLOCK rate, fail-open
and auth errors, labelled fraud missed, API latency p50 / p99 (stream-side), worst drift PSI, hours without a live
model, the serving run (SSM) and the alarms currently firing.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import boto3

NS = os.environ["CW_NAMESPACE"]
BUCKET = os.environ["MODEL_BUCKET"]
ACTIVE_PARAM = os.environ.get("ACTIVE_RUN_PARAM", "")
TOPIC = os.environ.get("ALERTS_TOPIC", "")
PREFIX = os.environ.get("ALARM_PREFIX", "")
cw = boto3.client("cloudwatch")
s3 = boto3.client("s3")
sns = boto3.client("sns")
ssm = boto3.client("ssm")

STREAM = [{"Name": "Service", "Value": "stream"}]
SCORING = [{"Name": "Service", "Value": "scoring"}]
COUNTS = ("Transactions", "Allowed", "Reviewed", "Blocked", "FailOpen", "AuthErrors", "LabelledFraud", "FraudMissed")


def _q(qid: str, name: str, dims: list, stat: str, period: int = 86400) -> dict:
    return {"Id": qid, "MetricStat": {"Metric": {"Namespace": NS, "MetricName": name, "Dimensions": dims},
                                      "Period": period, "Stat": stat}, "ReturnData": True}


def _data(queries: list, start: datetime, end: datetime) -> dict:
    out, token = {}, None
    while True:
        kw = {"MetricDataQueries": queries, "StartTime": start, "EndTime": end, "ScanBy": "TimestampAscending"}
        if token:
            kw["NextToken"] = token
        r = cw.get_metric_data(**kw)
        for m in r["MetricDataResults"]:
            out.setdefault(m["Id"], {"t": [], "v": []})
            out[m["Id"]]["t"] += [t.date().isoformat() for t in m["Timestamps"]]
            out[m["Id"]]["v"] += m["Values"]
        token = r.get("NextToken")
        if not token:
            return out


def build(now: datetime) -> dict:
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=7)
    qs = [_q(n.lower(), n, STREAM, "Sum") for n in COUNTS]
    qs += [_q("p50", "ApiLatency", STREAM, "p50", 7 * 86400), _q("p99", "ApiLatency", STREAM, "p99", 7 * 86400),
           _q("psi", "DriftPSIMax", SCORING, "Maximum", 7 * 86400),
           _q("live", "LiveModel", SCORING, "Minimum", 3600)]
    d = _data(qs, start, end)
    days = sorted({t for n in COUNTS for t in d.get(n.lower(), {}).get("t", [])})
    daily = []
    for day in days:
        row = {"day": day}
        for n in COUNTS:
            series = d.get(n.lower(), {"t": [], "v": []})
            row[n] = int(sum(v for t, v in zip(series["t"], series["v"]) if t == day))
        row["block_rate"] = round(row["Blocked"] / row["Transactions"], 4) if row["Transactions"] else None
        daily.append(row)
    total = {n: sum(r[n] for r in daily) for n in COUNTS}
    first = lambda k: (d.get(k, {}).get("v") or [None])[0]  # noqa: E731
    live = d.get("live", {}).get("v", [])
    try:
        run = ssm.get_parameter(Name=ACTIVE_PARAM)["Parameter"]["Value"] if ACTIVE_PARAM else "?"
    except Exception:  # noqa: BLE001
        run = "?"
    alarms = [a["AlarmName"] for a in cw.describe_alarms(StateValue="ALARM", AlarmNamePrefix=PREFIX)["MetricAlarms"]]
    return {
        "period": {"from": start.isoformat(), "to": end.isoformat()}, "serving_run": run, "daily": daily,
        "total": total,
        "block_rate": round(total["Blocked"] / total["Transactions"], 4) if total["Transactions"] else None,
        "fraud_missed_rate": round(total["FraudMissed"] / total["LabelledFraud"], 4) if total["LabelledFraud"] else None,
        "latency_ms": {"p50": first("p50"), "p99": first("p99")}, "drift_psi_max": first("psi"),
        "hours_without_live_model": sum(1 for v in live if v < 1), "alarms_firing": alarms,
    }


def markdown(r: dict) -> str:
    pct = lambda x: "n/a" if x is None else f"{100 * x:.2f}%"  # noqa: E731
    num = lambda x: "n/a" if x is None else f"{x:.1f}"  # noqa: E731
    psi = "n/a" if r["drift_psi_max"] is None else f"{r['drift_psi_max']:.3f}"
    lines = [f"# ARGUS weekly performance report ({r['period']['from'][:10]} to {r['period']['to'][:10]})", "",
             f"Serving run: **{r['serving_run']}**", "",
             "| | value |", "|---|---|",
             f"| transactions | {r['total']['Transactions']:,} |",
             f"| BLOCK rate | {pct(r['block_rate'])} |",
             f"| REVIEW | {r['total']['Reviewed']:,} |",
             f"| fail-open decisions | {r['total']['FailOpen']:,} |",
             f"| auth errors | {r['total']['AuthErrors']:,} |",
             f"| labelled fraud missed (ALLOW) | {r['total']['FraudMissed']:,} of {r['total']['LabelledFraud']:,} "
             f"({pct(r['fraud_missed_rate'])}) |",
             f"| API latency p50 / p99 (ms) | {num(r['latency_ms']['p50'])} / {num(r['latency_ms']['p99'])} |",
             f"| worst drift PSI | {psi} |",
             f"| hours without a live model | {r['hours_without_live_model']} |",
             f"| alarms firing now | {', '.join(r['alarms_firing']) or 'none'} |", "",
             "| day | transactions | ALLOW | REVIEW | BLOCK | BLOCK rate | fail-open |", "|---|---|---|---|---|---|---|"]
    for d in r["daily"]:
        lines.append(f"| {d['day']} | {d['Transactions']:,} | {d['Allowed']:,} | {d['Reviewed']:,} | {d['Blocked']:,} "
                     f"| {pct(d['block_rate'])} | {d['FailOpen']:,} |")
    return "\n".join(lines) + "\n"


def handler(_event, _context):
    r = build(datetime.now(timezone.utc))
    md, day = markdown(r), r["period"]["to"][:10]
    s3.put_object(Bucket=BUCKET, Key=f"reports/weekly/{day}.json", Body=json.dumps(r, indent=2).encode(),
                  ContentType="application/json")
    s3.put_object(Bucket=BUCKET, Key=f"reports/weekly/{day}.md", Body=md.encode(), ContentType="text/markdown")
    if TOPIC:
        sns.publish(TopicArn=TOPIC, Subject=f"ARGUS weekly report {day}", Message=md)
    return {"ok": True, "key": f"reports/weekly/{day}.md"}
