"""Daily drift check (MLOPS-02): PSI per feature and on the score, against the active run's training reference.

The reference (outputs/<run>/drift_reference.json, written by training) holds 10-bin distributions of every feature
and of the calibrated probability on naturally distributed data. This job reads the scoring API's own audit log
(every decision with its feature vector and probability), takes the decisions of the last `hours` scored by that
run, and computes the Population Stability Index per feature and on the score. PSI > 0.2 means a significant shift
(the CloudWatch alarm threshold on AWS). Results: outputs/_scoring/drift/<UTC date>.json (the latest is shown by
GET /admin/v1/drift, the platform's Stream page). `--publish` also puts the values to CloudWatch.

  python -m argus_api.drift [--config configs/prod_a100.yaml] [--hours 24] [--publish]

On the AWS GPU host a systemd timer runs it daily inside the scoring container (deploy/terraform).
"""
from __future__ import annotations

import argparse
import json
import math
import os
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .audit import _records

EPS = 1e-4
THRESHOLD = 0.2  # LLD / MLOPS-02: significant shift


def _missing(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def distribution(ref: dict, values: list) -> list[float]:
    """Observed proportions in the reference's bins (+ an "other" bin for unseen categories, + missing)."""
    n = len(values)
    if ref["kind"] == "numeric":
        counts = [0] * (len(ref["cuts"]) + 1)
        other = 0
    else:
        index = {c: i for i, c in enumerate(ref["categories"])}
        counts, other = [0] * len(index), 0
    missing = 0
    for v in values:
        if _missing(v):
            missing += 1
        elif ref["kind"] == "numeric":
            counts[bisect_right(ref["cuts"], float(v))] += 1
        else:
            key = str(bool(v)) if isinstance(v, bool) else str(v)
            if key in index:
                counts[index[key]] += 1
            else:
                other += 1
    return [c / n for c in counts] + [other / n, missing / n] if n else []


def psi(ref: dict, values: list) -> float | None:
    """Population Stability Index of `values` against a reference distribution (None without data)."""
    observed = distribution(ref, values)
    if not observed:
        return None
    present = 1.0 - float(ref.get("missing", 0.0))
    expected = [p * present for p in ref["proportions"]] + [0.0, float(ref.get("missing", 0.0))]
    return float(sum((o - e) * math.log(max(o, EPS) / max(e, EPS)) for o, e in zip(observed, expected)))


def decisions(audit_dir: Path, since: datetime, model_version: str | None) -> list[dict]:
    files = sorted(audit_dir.glob("audit*.jsonl"))
    out = []
    for path in files:
        for r in _records(path):
            if r.get("type") != "decision" or r.get("fraud_probability") is None:
                continue  # hard rules and fail-open replies carry no model output
            if model_version and r.get("model_version") != model_version:
                continue
            try:
                if datetime.fromisoformat(r["logged_at"]) < since:
                    continue
            except (KeyError, ValueError):
                continue
            out.append(r)
    return out


def check(outputs_dir: Path, run: str, hours: float = 24.0, model_version: str | None = None) -> dict:
    ref_path = outputs_dir / run / "drift_reference.json"
    now = datetime.now(timezone.utc)
    result: dict = {"run": run, "checked_at": now.isoformat(), "hours": hours, "threshold": THRESHOLD}
    if not ref_path.exists():
        return {**result, "status": "no_reference", "message": f"{ref_path} is missing (re-run the run's drift stage)"}
    ref = json.loads(ref_path.read_text(encoding="utf-8"))
    rows = decisions(outputs_dir / "_scoring", now - timedelta(hours=hours), model_version)
    result["n"] = len(rows)
    if len(rows) < 100:
        return {**result, "status": "too_few", "message": f"{len(rows)} decisions in {hours:g} h: PSI needs at least 100"}
    features = {name: psi(spec, [(r.get("feature_vector") or {}).get(name) for r in rows])
                for name, spec in ref.get("features", {}).items()}
    score = psi(ref["score"], [r["fraud_probability"] for r in rows]) if "score" in ref else None
    values = [v for v in [*features.values(), score] if v is not None]
    worst = max(values) if values else None
    return {**result, "status": "drift" if worst is not None and worst > THRESHOLD else "ok",
            "psi_max": worst, "psi_score": score, "psi": features,
            "drifted": sorted(k for k, v in features.items() if v is not None and v > THRESHOLD)
            + (["score"] if score is not None and score > THRESHOLD else [])}


def save(outputs_dir: Path, result: dict) -> Path:
    folder = outputs_dir / "_scoring" / "drift"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{datetime.now(timezone.utc):%Y-%m-%d}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return path


def latest(outputs_dir: Path) -> dict | None:
    folder = outputs_dir / "_scoring" / "drift"
    files = sorted(folder.glob("*.json")) if folder.exists() else []
    return json.loads(files[-1].read_text(encoding="utf-8")) if files else None


def publish(result: dict) -> None:
    """CloudWatch: DriftPSIMax (Service=scoring) and DriftPSI per feature (alarm > 0.2 on AWS)."""
    import boto3  # only on AWS (the GPU host's instance role allows PutMetricData)
    ns = os.environ.get("ARGUS_CW_NAMESPACE", "ARGUS")
    data = []
    if result.get("psi_max") is not None:
        data.append({"MetricName": "DriftPSIMax", "Dimensions": [{"Name": "Service", "Value": "scoring"}],
                     "Value": result["psi_max"]})
    for name, value in (result.get("psi") or {}).items():
        if value is not None:
            data.append({"MetricName": "DriftPSI", "Value": value, "Dimensions": [
                {"Name": "Service", "Value": "scoring"}, {"Name": "Feature", "Value": name}]})
    cw = boto3.client("cloudwatch")
    for i in range(0, len(data), 20):
        cw.put_metric_data(Namespace=ns, MetricData=data[i:i + 20])


def main() -> None:
    from argus_ft.config import load_config
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("ARGUS_CONFIG", "configs/prod_a100.yaml"))
    ap.add_argument("--run", default=None, help="default: the API's active run (from /v1/health), else RUN_NAME")
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--publish", action="store_true", help="also put the values to CloudWatch")
    a = ap.parse_args()
    cfg = load_config(a.config)
    run, version = a.run, None
    if not run:
        import httpx
        try:
            health = httpx.get(f"{a.url}/v1/health", timeout=5).json()
            run, version = health.get("active_run"), health.get("model_version")
        except (httpx.HTTPError, ValueError):
            run = None
        run = run or os.environ.get("RUN_NAME")
    if not run:
        raise SystemExit("no active run: nothing to check (activate a candidate first)")
    result = check(Path(cfg.output_dir), run, a.hours, version)
    path = save(Path(cfg.output_dir), result)
    print(json.dumps({k: result.get(k) for k in ("run", "status", "n", "psi_max", "drifted", "message")}))
    print(f"-> {path}")
    if a.publish and result.get("psi_max") is not None:
        publish(result)


if __name__ == "__main__":
    main()
