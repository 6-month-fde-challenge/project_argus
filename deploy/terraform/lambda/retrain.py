"""Retrain Lambda: starts, lists, stops and reaps Hyperstack training VMs (Plan D: training runs on Hyperstack only).

Payloads (the console invokes it synchronously; the EventBridge schedules and the reaper schedule asynchronously):
  {"action": "start", "profile": "prod"|"smoke", "run_name": "<run>", "requested_by": "..", "approved_by": "..",
   "reason": ".."}                         -> {"ok": true, "vm_id", "vm_name", "status"} | {"ok": false, "error"}
  {"action": "status"}                      -> {"vms": [{"id", "name", "status", "created_at", "run_name", "profile"}]}
  {"action": "stop", "vm_id": <id>}         -> {"ok": true} | {"ok": false, "error"}
  {"action": "reap"}                        -> deletes VMs whose bundle reached S3, or that ran past the time limit

A started VM gets a cloud-init script that downloads the training code (presigned S3 URL) and its .env (presigned,
written by this function from the <name>/training secret, deleted by the reaper), sets up the VM, trains the profile
and uploads the bundle to the hand-over prefix with the upload-only key. The VM never holds the Hyperstack key: the
reaper (every 30 min) deletes it once the bundle is in S3 (handover/<run>/bundle.json or models/<run>/bundle.json),
or once it has run longer than TRAINING_MAX_HOURS (overrun guard). One training VM at a time.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone

import boto3

from hyperstack_api import Hyperstack, HyperstackError, run_of, vm_name

PREFIX = "argus-train"
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
PROFILES = ("prod", "smoke")
BUCKET = os.environ["MODEL_BUCKET"]
SECRET = os.environ["TRAINING_SECRET"]
CODE_PARAM = os.environ["CODE_PARAM"]  # SSM: the S3 key of the code tarball ops.py deploy uploaded
MAX_HOURS = float(os.environ.get("TRAINING_MAX_HOURS", "30"))
TOPIC = os.environ.get("ALERTS_TOPIC", "")
HS = json.loads(os.environ["HYPERSTACK"])  # region, flavor, image, environment, keypair
s3 = boto3.client("s3")
ssm = boto3.client("ssm")
sns = boto3.client("sns")
secrets = boto3.client("secretsmanager")

# keys of the training secret that the VM's .env receives (never logged)
VM_ENV_KEYS = ("SUPABASE_URL", "SUPABASE_KEY", "HF_TOKEN", "ARGUS_HANDOVER_KEY_ID", "ARGUS_HANDOVER_KEY_SECRET",
               "PIP_INDEX_URL")


def _secret() -> dict:
    return json.loads(secrets.get_secret_value(SecretId=SECRET)["SecretString"] or "{}")


def _api(sec: dict) -> Hyperstack:
    key = sec.get("HYPERSTACK_API_KEY")
    if not key:
        raise HyperstackError("HYPERSTACK_API_KEY is not in the training secret: run python deploy/ops.py secrets")
    return Hyperstack(key)


def _notify(subject: str, text: str) -> None:
    if TOPIC:
        sns.publish(TopicArn=TOPIC, Subject=subject[:99], Message=text)


def _exists(key: str) -> bool:
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except s3.exceptions.ClientError:
        return False


def _created(vm: dict) -> datetime | None:
    raw = vm.get("created_at") or ""
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            t = datetime.strptime(raw.replace("Z", "+00:00"), fmt)
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _labels(vm: dict) -> dict:
    out = {}
    for lab in vm.get("labels") or []:
        text = lab.get("label", "") if isinstance(lab, dict) else str(lab)
        if "=" in text:
            k, v = text.split("=", 1)
            out[k] = v
    return out


def _describe(vm: dict) -> dict:
    labels = _labels(vm)
    return {"id": vm.get("id"), "name": vm.get("name"), "status": vm.get("status"), "created_at": vm.get("created_at"),
            "run_name": labels.get("run") or run_of(PREFIX, vm.get("name", "")), "profile": labels.get("profile")}


def _user_data(code_url: str, env_url: str, profile: str, run: str) -> str:
    return f"""#!/bin/bash
# ARGUS scheduled training (cloud-init). Log: /var/log/argus-train.log
exec > >(tee -a /var/log/argus-train.log) 2>&1
set -eux
mkdir -p /home/ubuntu/argus && cd /home/ubuntu/argus
for i in 1 2 3 4 5; do curl -fsSL '{code_url}' | tar xz && break || sleep 20; done
curl -fsSL '{env_url}' -o .env && chmod 600 .env
chown -R ubuntu:ubuntu /home/ubuntu/argus
sudo -u ubuntu env PROFILE={profile} bash deploy/hyperstack/setup_vm.sh
sudo -u ubuntu env PROFILE={profile} RUN_NAME={run} FORCE=1 bash deploy/hyperstack/train.sh
"""


def start(event: dict) -> dict:
    profile, run = event.get("profile", "prod"), event.get("run_name") or ""
    if profile not in PROFILES:
        return {"ok": False, "error": f"profile must be one of {', '.join(PROFILES)}"}
    if not RUN_RE.match(run):
        return {"ok": False, "error": "run_name: lower-case letters, digits, _ and - (2-63), e.g. argus_202612"}
    if _exists(f"models/{run}/bundle.json"):
        return {"ok": False, "error": f"run {run} is already registered: choose another run name"}
    sec = _secret()
    api = _api(sec)
    running = api.vms(PREFIX)
    if running:
        return {"ok": False, "error": f"a training VM is already running ({running[0].get('name')}): one at a time"}
    code_key = ssm.get_parameter(Name=CODE_PARAM)["Parameter"]["Value"]
    if code_key in ("", "none") or not _exists(code_key):
        return {"ok": False, "error": "no code tarball in S3 yet: run python deploy/ops.py deploy"}
    missing = [k for k in ("SUPABASE_URL", "SUPABASE_KEY", "ARGUS_HANDOVER_KEY_ID", "ARGUS_HANDOVER_KEY_SECRET")
               if not sec.get(k)] + (["HF_TOKEN"] if profile == "prod" and not sec.get("HF_TOKEN") else [])
    if missing:
        return {"ok": False, "error": f"the training secret lacks {', '.join(missing)}: run python deploy/ops.py secrets"}

    env = {k: sec[k] for k in VM_ENV_KEYS if sec.get(k)}
    env.update(ARGUS_MODEL_BUCKET=BUCKET, AWS_REGION=os.environ["AWS_REGION"], ARGUS_PROFILE=profile)
    env_key = f"retrain/{run}/env"
    s3.put_object(Bucket=BUCKET, Key=env_key, Body="".join(f"{k}={v}\n" for k, v in env.items()).encode())  # bucket default: the stack KMS key
    ttl = 6 * 3600
    code_url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": code_key}, ExpiresIn=ttl)
    env_url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": env_key}, ExpiresIn=ttl)

    api.ensure_environment(HS["environment"], HS["region"])
    if sec.get("HYPERSTACK_SSH_PUBLIC_KEY"):
        api.ensure_keypair(HS["keypair"], HS["environment"], sec["HYPERSTACK_SSH_PUBLIC_KEY"])
    name = vm_name(PREFIX, run)
    vm = api.create_vm(name, HS["environment"], HS["flavor"], HS["image"], HS["keypair"],
                       user_data=_user_data(code_url, env_url, profile, run),
                       labels=["argus", f"run={run}", f"profile={profile}"])
    who = f"requested by {event.get('requested_by', '?')}, approved by {event.get('approved_by', '?')}"
    _notify(f"ARGUS training started: {run}", f"Profile {profile}, VM {name} ({vm.get('id')}), {who}. "
            f"Reason: {event.get('reason', '-')}. The VM is deleted when the bundle reaches S3 or after {MAX_HOURS:.0f} h.")
    return {"ok": True, "vm_id": vm.get("id"), "vm_name": name, "status": vm.get("status")}


def status(_event: dict) -> dict:
    return {"vms": [_describe(v) for v in _api(_secret()).vms(PREFIX)]}


def stop(event: dict) -> dict:
    api = _api(_secret())
    vm_id = event.get("vm_id")
    names = {str(v.get("id")): v.get("name") for v in api.vms(PREFIX)}
    if str(vm_id) not in names:
        return {"ok": False, "error": f"no training VM {vm_id}"}
    api.delete_vm(vm_id)
    _notify(f"ARGUS training VM deleted: {names[str(vm_id)]}", f"Stopped by {event.get('requested_by', 'the console')}.")
    return {"ok": True}


def reap(_event: dict) -> dict:
    sec = _secret()
    if not sec.get("HYPERSTACK_API_KEY"):
        return {"ok": True, "deleted": []}
    api, deleted, now = _api(sec), [], datetime.now(timezone.utc)
    for vm in api.vms(PREFIX):
        d = _describe(vm)
        run, created = d["run_name"], _created(vm)
        # without labels the run comes back from the VM name (every "-" read as "_"): try both spellings
        names = {run, run.replace("_", "-")}
        landed = any(_exists(f"handover/{n}/bundle.json") or _exists(f"models/{n}/bundle.json") for n in names)
        hours = (now - created).total_seconds() / 3600 if created else 0.0
        failed = (vm.get("status") or "").upper() == "ERROR"
        if landed or failed or hours > MAX_HOURS:
            api.delete_vm(vm["id"])
            for n in names:
                s3.delete_object(Bucket=BUCKET, Key=f"retrain/{n}/env")
            why = "bundle uploaded" if landed else ("VM in ERROR" if failed else f"over {MAX_HOURS:.0f} h (overrun guard)")
            deleted.append({"name": d["name"], "why": why})
            _notify(f"ARGUS training VM deleted: {d['name']}", f"Run {run}: {why}.")
    return {"ok": True, "deleted": deleted}


ACTIONS = {"start": start, "status": status, "stop": stop, "reap": reap}


def handler(event, _context):
    action = (event or {}).get("action", "")
    if action == "start" and "{yyyymm}" in (event.get("run_name") or ""):  # scheduled runs: argus_{yyyymm}
        event = {**event, "run_name": event["run_name"].replace("{yyyymm}", time.strftime("%Y%m", time.gmtime()))}
    fn = ACTIONS.get(action)
    if not fn:
        return {"ok": False, "error": f"action must be one of {', '.join(ACTIONS)}"}
    try:
        return fn(event)
    except HyperstackError as e:
        return {"ok": False, "error": str(e)}
