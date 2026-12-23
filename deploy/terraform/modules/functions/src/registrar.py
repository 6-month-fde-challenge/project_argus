"""Registrar Lambda: a training bundle reached the hand-over prefix -> verify, copy, register, notify.

Trigger: S3 ObjectCreated on handover/<run>/bundle.json (the uploader writes bundle.json LAST), or a manual
  aws lambda invoke --function-name <name>-registrar --payload '{"run": "<run>"}' out.json
Steps:
  1. read handover/<run>/bundle.json ({run, status, files: [{path, bytes, sha256}]})
  2. every file: stream it, check bytes + sha256, copy it to models/<run>/<path> (server-side, If-Match the verified
     ETag; the copy carries x-amz-meta-sha256 so a retry skips files already done)
  3. copy bundle.json to models/<run>/bundle.json LAST (the GPU host serves only runs that have it)
  4. register the run in MLflow: registered model "argus-fraud", a version with source s3://<bucket>/models/<run>
     and tags run / status (the bundle's run status: production, candidate, test, ...)
  5. SNS: registered (or why not); the hand-over copy is deleted after success
A run whose files do not match is NOT copied (the hand-over files stay for inspection; SNS says which file).
Runs longer than the Lambda limit resume: the S3 event retries (twice), and a retry skips the files already copied.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import unquote_plus

import boto3
from boto3.s3.transfer import TransferConfig

BUCKET = os.environ["MODEL_BUCKET"]
MLFLOW = os.environ.get("MLFLOW_URL", "").rstrip("/")
MODEL_NAME = os.environ.get("MLFLOW_MODEL_NAME", "argus-fraud")
TOPIC = os.environ.get("ALERTS_TOPIC", "")
RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
s3 = boto3.client("s3")
sns = boto3.client("sns")
COPY = TransferConfig(multipart_threshold=512 * 1024 ** 2, multipart_chunksize=256 * 1024 ** 2, max_concurrency=8)


class BundleError(RuntimeError):
    pass


def _notify(subject: str, text: str) -> None:
    print(f"{subject}: {text}")
    if TOPIC:
        sns.publish(TopicArn=TOPIC, Subject=subject[:99], Message=text)


def _safe(path: str) -> bool:
    return bool(path) and not path.startswith("/") and ".." not in path.split("/") and "\\" not in path


def _done(key: str, sha: str) -> bool:
    try:
        return s3.head_object(Bucket=BUCKET, Key=key).get("Metadata", {}).get("sha256") == sha
    except s3.exceptions.ClientError:
        return False


def _verify_copy(run: str, f: dict) -> None:
    src, dst = f"handover/{run}/{f['path']}", f"models/{run}/{f['path']}"
    if _done(dst, f["sha256"]):
        return
    obj = s3.get_object(Bucket=BUCKET, Key=src)
    h, n = hashlib.sha256(), 0
    for chunk in obj["Body"].iter_chunks(8 * 1024 ** 2):
        h.update(chunk)
        n += len(chunk)
    if n != int(f["bytes"]) or h.hexdigest() != f["sha256"]:
        raise BundleError(f"{f['path']}: {n} bytes, sha256 {h.hexdigest()[:12]}.. (bundle.json: {f['bytes']} bytes, "
                          f"{f['sha256'][:12]}..)")
    s3.copy({"Bucket": BUCKET, "Key": src}, BUCKET, dst, Config=COPY,
            ExtraArgs={"CopySourceIfMatch": obj["ETag"], "MetadataDirective": "REPLACE",
                       "Metadata": {"sha256": f["sha256"], "run": run}})


def _mlflow(path: str, body: dict) -> dict:
    req = urllib.request.Request(f"{MLFLOW}/api/2.0/mlflow/{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        if "RESOURCE_ALREADY_EXISTS" in text:
            return {}
        raise RuntimeError(f"MLflow {path}: HTTP {e.code} {text[:300]}") from e


def _register(run: str, bundle: dict) -> str:
    if not MLFLOW:
        return "MLflow not configured"
    status = str(bundle.get("status") or "unknown")
    _mlflow("registered-models/create", {"name": MODEL_NAME, "description": "ARGUS fraud scoring runs (Plan D)"})
    out = _mlflow("model-versions/create", {
        "name": MODEL_NAME, "source": f"s3://{BUCKET}/models/{run}",
        "description": f"run {run}: {status}" + (f" ({bundle['status_reason']})" if bundle.get("status_reason") else ""),
        "tags": [{"key": "run", "value": run}, {"key": "status", "value": status},
                 {"key": "bundle_created", "value": str(bundle.get("created", ""))}]})
    return f"MLflow {MODEL_NAME} version {out.get('model_version', {}).get('version', '?')}"


def _delete_handover(run: str) -> None:
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"handover/{run}/")
    for page in pages:
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=BUCKET, Delete={"Objects": keys, "Quiet": True})


def register(run: str) -> dict:
    if not RUN_RE.match(run) or run.startswith("_"):
        raise BundleError(f"bad run name {run!r}")
    bundle = json.loads(s3.get_object(Bucket=BUCKET, Key=f"handover/{run}/bundle.json")["Body"].read())
    if bundle.get("run") not in (None, run):
        raise BundleError(f"bundle.json names run {bundle.get('run')!r}, uploaded as {run!r}")
    files = bundle.get("files") or []
    if not files:
        raise BundleError("bundle.json lists no files")
    for f in files:
        if not _safe(f.get("path", "")) or not re.fullmatch(r"[0-9a-f]{64}", f.get("sha256", "")):
            raise BundleError(f"bad entry in bundle.json: {f!r}")
    for f in files:
        _verify_copy(run, f)
    s3.copy_object(Bucket=BUCKET, Key=f"models/{run}/bundle.json",
                   CopySource={"Bucket": BUCKET, "Key": f"handover/{run}/bundle.json"})
    total = sum(int(f["bytes"]) for f in files)
    try:
        reg = _register(run, bundle)
    except Exception as e:  # noqa: BLE001 - the files are copied; only the MLflow entry is missing
        # the hand-over stays: a retry reads its bundle.json (copies already made are skipped by their sha256), from
        # the console (Registry: register again) or `python deploy/ops.py register <run>`
        _notify(f"ARGUS run NOT registered in MLflow: {run}",
                f"{len(files)} files verified and copied to s3://{BUCKET}/models/{run}/, but MLflow refused or was "
                f"unreachable: {e}. The hand-over is kept: register it again from the console (Registry) or with "
                f"python deploy/ops.py register {run}.")
        return {"ok": False, "run": run, "error": f"MLflow registration failed: {e}"}
    _delete_handover(run)
    _notify(f"ARGUS run registered: {run}", f"{len(files)} files ({total / 1024 ** 3:.2f} GiB) verified (sha256) and "
            f"copied to s3://{BUCKET}/models/{run}/. Run status: {bundle.get('status')}. {reg}. "
            "Activate it from the console (Runs) after review.")
    return {"ok": True, "run": run, "files": len(files), "status": bundle.get("status")}


def handler(event, _context):
    runs = []
    if event.get("run"):
        runs.append(event["run"])
    for rec in event.get("Records", []):
        key = unquote_plus(rec["s3"]["object"]["key"])
        m = re.fullmatch(r"handover/([^/]+)/bundle\.json", key)
        if m:
            runs.append(m.group(1))
    results = []
    for run in runs:
        try:
            results.append(register(run))
        except BundleError as e:
            _notify(f"ARGUS bundle REJECTED: {run}", f"{e}. Nothing was copied to models/{run}/ for the failing "
                    "file; the hand-over files stay for inspection. Upload the run again (bundle.sh upload).")
            results.append({"ok": False, "run": run, "error": str(e)})
    return {"results": results}
