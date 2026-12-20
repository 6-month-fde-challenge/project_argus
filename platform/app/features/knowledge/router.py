"""/api/v1/data and /api/v1/docs - the dataset behind the runs, and the client documents + diagrams.

The dataset's database (RDS PostgreSQL, database argus_data: argus_sample_data/sql/argus_dataset.sql) is loaded by
the dataset Lambda inside the VPC. The AWS console reads its report live and starts a (re-)ingest through it, the way
it starts training through the retrain Lambda. On a PC the console shows the last report `ops.py dataset` (AWS) and
`rehearse.py dataset` (the stack on Floci) received; the ingest itself runs there as an Operations action, which runs
the same command as the scripts (deploy/ops_actions.json). TR-DATA-01..09.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from ...core.auth import current_identity
from ...core.container import Container, get_container
from ...core.errors import AppError, Conflict, UpstreamError
from ...infra.runs_repo import load_json

router = APIRouter(tags=["knowledge"])


@router.get("/data/overview")
def data_overview(c: Container = Depends(get_container)):
    raw = c.settings.data_dir / "raw"
    card = raw / "DATA_CARD.md"
    quality, manifest = load_json(raw / "quality_report.json") or {}, load_json(raw / "manifest.json") or {}
    return {
        "data_card": card.read_text(encoding="utf-8") if card.exists() else None,
        "dataset_id": manifest.get("dataset_id"), "version": manifest.get("version"),
        "label_snapshot": manifest.get("label_snapshot"), "counts": manifest.get("counts"),
        "observed": quality.get("observed"), "fraud_rate": quality.get("main_fraud_rate"),
        "corpus_tokens": quality.get("estimated_tokens_by_corpus"), "pii_audit": quality.get("pii_pattern_audit"),
        "rules": load_json(raw / "rules_config.json"),
    }


REPORT_TARGETS = ("aws", "floci")   # training/outputs/_dataset/<target>.json (ops.py dataset, rehearse.py dataset)


class IngestRequest(BaseModel):
    force: bool = False     # reset and reload every table (Re-ingest), else load what is missing / a new version
    reason: str = ""


def _on_aws(c: Container) -> bool:
    return c.settings.deployment == "aws" and bool(c.settings.dataset_function)


def _invoke_dataset(c: Container, payload: dict, wait: bool = True) -> dict:
    """The dataset Lambda: `report` answers in seconds; an ingest is started asynchronously ("Event": it runs for a
    minute or two, longer than a request through the load balancer may) and the page then polls the report."""
    import boto3
    from botocore.config import Config
    s = c.settings
    client = boto3.client("lambda", region_name=s.aws_region,
                          config=Config(read_timeout=60, retries={"total_max_attempts": 1}))
    try:
        r = client.invoke(FunctionName=s.dataset_function, InvocationType="RequestResponse" if wait else "Event",
                          Payload=json.dumps(payload).encode())
    except Exception as e:  # noqa: BLE001 - botocore errors and timeouts alike
        raise UpstreamError(f"dataset Lambda: {e}") from e
    if not wait:
        return {"started": True}
    body = json.loads(r["Payload"].read() or b"{}")
    if r.get("FunctionError"):
        raise UpstreamError(f"dataset Lambda failed: {body.get('errorMessage') or body}")
    return body


@router.get("/data/database")
async def database(c: Container = Depends(get_container)):
    """The dataset's database: rows per table against the manifest, the data-quality checks, the class balance and
    the ingest log. AWS: live from the dataset Lambda. A PC: the last reports received (AWS, the stack on Floci)."""
    if _on_aws(c):
        rep = await asyncio.to_thread(_invoke_dataset, c, {"action": "report"})
        rep = {**rep, "target": "aws", "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        return {"mode": "aws", "can_ingest": True, "reports": [rep]}
    folder = c.settings.outputs_dir / "_dataset"
    reports = [r for t in REPORT_TARGETS if (r := load_json(folder / f"{t}.json"))]
    return {"mode": "local", "can_ingest": False, "reports": reports}


@router.post("/data/database/ingest")
async def ingest(req: IngestRequest, c: Container = Depends(get_container)):
    """AWS console: start an ingest (force: a re-ingest that reloads every table). A PC has no database of its own:
    the Operations actions "Dataset to AWS" / "Dataset to the local AWS stack" run ops.py / rehearse.py dataset."""
    if not _on_aws(c):
        raise Conflict("the database is on AWS: on this machine use Operations -> Dataset to AWS "
                       "(python deploy/ops.py dataset) or Dataset to the local AWS stack (rehearse.py dataset)")
    current = await asyncio.to_thread(_invoke_dataset, c, {"action": "report"})
    if any(r.get("status") == "running" for r in (current.get("runs") or [])[:1]):
        raise AppError("an ingest is running: wait for it to finish (the page shows it)")
    await asyncio.to_thread(_invoke_dataset, c, {"action": "ingest", "force": req.force}, False)
    who = current_identity.get()
    user = who.user if who else "local"
    c.changes.add("dataset", f"{'re-ingest (reload every table)' if req.force else 'ingest'} of the dataset started",
                  {"force": req.force, "function": c.settings.dataset_function},
                  {"requested_by": user, "reason": req.reason})
    return {"started": True, "force": req.force}


@router.get("/docs/documents")
def documents(c: Container = Depends(get_container)):
    return c.docs.documents()


@router.get("/docs/documents/{name}", response_class=HTMLResponse)
def document(name: str, c: Container = Depends(get_container)):
    return c.docs.document_html(name)


@router.get("/docs/diagrams")
def diagrams(c: Container = Depends(get_container)):
    return c.docs.diagram_list()


@router.get("/docs/diagrams/{name}")
def diagram(name: str, c: Container = Depends(get_container)):
    content, media_type = c.docs.diagram(name)
    return Response(content=content, media_type=media_type, headers={"Cache-Control": "max-age=3600"})
