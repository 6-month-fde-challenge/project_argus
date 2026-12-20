"""The dataset Lambda: loads the dataset from the data bucket into the stack's PostgreSQL database (RDS, database
argus_data) and reports on it. It runs inside the VPC because the database is private (reachable from this Lambda and
MLflow only); everything it does is argus_sample_data/ingest.py, bundled next to this file with sql/ and the driver.

Events (synchronous, or "Event" from the AWS console, which then polls `report`):
    {"action": "ingest"}                  create -> load -> lockdown -> report; a new version in dataset/current.json
                                          resets the tables first (rows already there are kept otherwise)
    {"action": "ingest", "force": true}   reset and reload (the console's Re-ingest)
    {"action": "report"}                  the database against the manifest: rows per table, data-quality checks,
                                          class balance, the ingest log; {"loaded": false} before the first ingest

Started by `python deploy/ops.py dataset` (part of up / deploy and the GitHub deploy workflow) and the AWS console's
Dataset page. TR-DATA-01..09 (the dataset), NFR-SEC (private database, SSL, encrypted at rest).
"""
from __future__ import annotations

import os
import traceback
from urllib.parse import quote

import ingest


def _url(database: str) -> str:
    return (f"postgresql://{quote(os.environ['DB_USER'], safe='')}:{quote(os.environ['DB_PASSWORD'], safe='')}"
            f"@{os.environ['DB_HOST']}:{os.environ.get('DB_PORT', '5432')}/{database}"
            f"?sslmode={os.environ.get('DB_SSLMODE', 'require')}")


def handler(event, context=None):
    event = event or {}
    action = event.get("action", "report")
    if action not in ("ingest", "report"):
        return {"ok": False, "error": f"unknown action {action!r}: ingest or report"}
    name = os.environ.get("DB_NAME", "argus_data")
    try:
        source = ingest.Source(f"s3://{os.environ['DATA_BUCKET']}")
    except Exception as e:  # noqa: BLE001 - no dataset in S3 yet
        return {"ok": False, "loaded": False, "error": f"no dataset in s3://{os.environ['DATA_BUCKET']}: {e}. "
                                                       "Run python deploy/ops.py dataset"}
    try:
        created = ingest.ensure_database(_url(os.environ.get("DB_ADMIN_DATABASE", "postgres")), name) \
            if action == "ingest" else False
        con = ingest.connect(_url(name))
    except Exception as e:  # noqa: BLE001
        if action == "report":
            return {"ok": False, "loaded": False, "error": f"database {name} not reachable or not created yet: {e}"}
        raise
    try:
        if action == "report":
            rep = ingest.report(con, source.manifest)
        else:
            lines: list[str] = [f"database {name} created"] if created else []
            rep = ingest.database(con, source, bool(event.get("force")), log=lines.append)
            rep["log"] = lines
            print("\n".join(lines))
        rep["loaded"] = all(t["rows"] is not None for t in rep["tables"])
        rep["database"], rep["source"] = name, source.where
        return rep
    except SystemExit as e:  # ingest's refusals (another ingest running, a shard with other columns)
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        con.close()
