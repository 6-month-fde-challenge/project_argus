"""MLOPS-02: the daily drift report puts DriftPSIMax and DriftPSI per feature to CloudWatch (argus_api.drift.publish),
where the drift alarm watches DriftPSIMax > 0.2. AWS is Floci (CLAUDE.md): the metrics are read back from it."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from argus_api import drift

from .conftest import floci_client


def published(namespace: str) -> dict[tuple, float]:
    """{(metric, dimensions...): the latest value} as CloudWatch has them."""
    cw, now, out = floci_client("cloudwatch"), datetime.now(timezone.utc), {}
    for m in cw.list_metrics(Namespace=namespace)["Metrics"]:
        dims = tuple(sorted((d["Name"], d["Value"]) for d in m["Dimensions"]))
        stats = cw.get_metric_statistics(Namespace=namespace, MetricName=m["MetricName"], Dimensions=m["Dimensions"],
                                         StartTime=now - timedelta(minutes=10), EndTime=now + timedelta(minutes=1),
                                         Period=60, Statistics=["Maximum"])["Datapoints"]
        out[(m["MetricName"], *dims)] = max(p["Maximum"] for p in stats)
    return out


def test_publish_puts_the_worst_psi_and_every_feature_with_a_value(floci, monkeypatch):
    ns = floci.name("Argus-test")
    monkeypatch.setenv("ARGUS_CW_NAMESPACE", ns)
    drift.publish({"psi_max": 0.31, "psi": {"amount_to_avg_ratio": 0.31, "hour_of_day": 0.02, "is_night": None}})
    svc = ("Service", "scoring")
    assert published(ns) == {
        ("DriftPSIMax", svc): 0.31,
        ("DriftPSI", ("Feature", "amount_to_avg_ratio"), svc): 0.31,
        ("DriftPSI", ("Feature", "hour_of_day"), svc): 0.02,       # a feature without a value is not published
    }


def test_publish_sends_more_than_twenty_metrics_in_batches(floci, monkeypatch):
    ns = floci.name("Argus-test")
    monkeypatch.setenv("ARGUS_CW_NAMESPACE", ns)
    features = {f"f{i:02d}": i / 100 for i in range(25)}            # 26 metrics: PutMetricData takes at most 20
    drift.publish({"psi_max": 0.24, "psi": features})
    got = published(ns)
    assert len(got) == 26 and got[("DriftPSI", ("Feature", "f24"), ("Service", "scoring"))] == 0.24


def test_nothing_to_publish_when_there_was_no_traffic(floci, monkeypatch):
    ns = floci.name("Argus-test")
    monkeypatch.setenv("ARGUS_CW_NAMESPACE", ns)
    drift.publish({"psi_max": None, "psi": {}})
    assert published(ns) == {}
