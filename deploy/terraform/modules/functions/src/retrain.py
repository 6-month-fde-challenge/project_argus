"""Retrain Lambda: starts, lists, stops and reaps Hyperstack training VMs (Plan D: training runs on Hyperstack only).

Payloads (the console invokes it synchronously; the EventBridge schedules and the reaper schedule asynchronously):
  {"action": "start", "profile": "prod"|"smoke"|<profile>, "run_name": "<run>", "requested_by": "..",
   "approved_by": "..", "reason": "..", "overrides": ["key=value", ..], "flavor": "n3-A100x2", "resume": false}
                                            -> {"ok": true, "vm_id", "vm_name", "status"} | {"ok": false, "error"}
  {"action": "status"}                      -> {"vms": [...], "flavors": [...], "flavor": default, "profiles": [...],
                                                "resumable": [{"run", "bytes", "modified"}]}
  {"action": "stop", "vm_id": <id>}         -> {"ok": true} | {"ok": false, "error"}
  {"action": "reap"}                        -> deletes VMs whose bundle reached S3, that reported a failure
                                               (handover/<run>/FAILED), or that ran past the time limit

A started VM gets a cloud-init script that downloads the training code, the dataset archive
(s3://<data bucket>/dataset/argus-sample-data.tar.gz, which ops.py deploy uploads) and its .env (all presigned,
written by this function from the <name>/training secret, deleted by the reaper), sets up the VM, trains the profile
and uploads the bundle to the hand-over prefix with the upload-only key. The VM never holds the Hyperstack key: the
reaper (every 30 min) deletes it once the bundle is in S3 (handover/<run>/bundle.json or models/<run>/bundle.json),
once the VM reported a failure (handover/<run>/FAILED: exit code + last log lines, e-mailed with the alert), or once
it has run longer than TRAINING_MAX_HOURS (overrun guard). One training VM at a time. HF_TOKEN is optional.

Profiles: prod, smoke, or any profile `ops.py deploy` uploaded with the code (s3://<models>/code/configs/<name>.yaml).
Overrides (key=value, argus_ft --set) change single settings for this run; the console checks their keys against the
profile first. Flavor: one of HYPERSTACK.flavors (Terraform variable hyperstack.flavors; default HYPERSTACK.flavor).
Resume: a run that failed half way uploaded its finished stages to handover/<run>/partial.tar (upload_partial.sh); a
resumed start unpacks them on the new VM and the ladder continues from its first unfinished stage (FR-ML / LLD 5.4).

VMs started from an operator's machine (hs.py, argus-laptop-*) are that machine's to delete. The reaper deletes one
only when its machine evidently stopped looking after it: the run reached S3 (or reported a failure) after the VM was
created, more than LAPTOP_GRACE_HOURS ago (the machine downloads and deletes within minutes when it is on). It never
deletes one whose run is saved nowhere (that would destroy the run), nor one kept on purpose (label keep=1); past the
time limit it e-mails once instead.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from datetime import datetime, timedelta, timezone

import boto3

from hyperstack_api import API, Hyperstack, HyperstackError, run_of, vm_name

PREFIX = "argus-train"            # VMs this Lambda creates: the reaper and the console's status act on these
LAPTOP_PREFIX = "argus-laptop"    # VMs hs.py creates from an operator's machine (see above)
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
OVERRIDE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*=[^\r\n\x00]{0,300}$")   # = deploy/ops_catalog.py
MAX_OVERRIDES = 40
PROFILES = ("prod", "smoke")      # always offered; other profiles when the deployed code has them
BUCKET = os.environ["MODEL_BUCKET"]
DATA_BUCKET = os.environ["DATA_BUCKET"]  # the dataset (argus_sample_data/ingest.py: dataset/...)
DATASET_KEY = os.environ["DATASET_KEY"]  # dataset/argus-sample-data.tar.gz (Terraform local.dataset_key)
SECRET = os.environ["TRAINING_SECRET"]
CODE_PARAM = os.environ["CODE_PARAM"]  # SSM: the S3 key of the code tarball ops.py deploy uploaded
MAX_HOURS = float(os.environ.get("TRAINING_MAX_HOURS", "30"))
LAPTOP_GRACE_HOURS = float(os.environ.get("LAPTOP_GRACE_HOURS", "2"))
TOPIC = os.environ.get("ALERTS_TOPIC", "")
HS = json.loads(os.environ["HYPERSTACK"])  # region, flavor, flavors, image, environment, keypair
FLAVORS = list(dict.fromkeys([HS["flavor"], *(HS.get("flavors") or [])]))
CONFIGS = "code/configs/"         # the profiles of the deployed code (ops.py upload_code)
REAP_EVERY_H = 0.5                # the reaper's schedule: one overrun e-mail per VM
s3 = boto3.client("s3")
ssm = boto3.client("ssm")
sns = boto3.client("sns")
secrets = boto3.client("secretsmanager")

# keys of the training secret that the VM's .env receives (never logged)
VM_ENV_KEYS = ("HF_TOKEN", "ARGUS_HANDOVER_KEY_ID", "ARGUS_HANDOVER_KEY_SECRET", "PIP_INDEX_URL")


def _secret() -> dict:
    return json.loads(secrets.get_secret_value(SecretId=SECRET)["SecretString"] or "{}")


def _api(sec: dict) -> Hyperstack:
    key = sec.get("HYPERSTACK_API_KEY")
    if not key:
        raise HyperstackError("HYPERSTACK_API_KEY is not in the training secret: run python deploy/ops.py secrets")
    # HYPERSTACK_API_URL: only the local rehearsal sets it (its Hyperstack stand-in on the emulator's network);
    # Terraform never does, so on AWS this is always the real API
    return Hyperstack(key, os.environ.get("HYPERSTACK_API_URL") or API)


def _notify(subject: str, text: str) -> None:
    if TOPIC:
        sns.publish(TopicArn=TOPIC, Subject=subject[:99], Message=text)


def _head(key: str, bucket: str = "") -> dict | None:
    try:
        return s3.head_object(Bucket=bucket or BUCKET, Key=key)
    except s3.exceptions.ClientError:
        return None


def _exists(key: str, bucket: str = "") -> bool:
    return _head(key, bucket) is not None


def _landed(run_names: set[str], since: datetime | None) -> datetime | None:
    """When the run's bundle reached S3 (hand-over or registered), if it did after `since` (the VM's creation): a
    bundle older than the VM belongs to an earlier run of the same name."""
    for n in run_names:
        for key in (f"handover/{n}/bundle.json", f"models/{n}/bundle.json"):
            h = _head(key)
            if h and (since is None or h["LastModified"] >= since):
                return h["LastModified"]
    return None


def _failure(run_names: set[str], since: datetime | None) -> tuple[str, datetime] | None:
    """handover/<run>/FAILED written by this VM (report_failure.sh: the exit code and the last log lines), or None.
    A report older than the VM belongs to an earlier run of the same name and is ignored."""
    for n in run_names:
        try:
            obj = s3.get_object(Bucket=BUCKET, Key=f"handover/{n}/FAILED")
        except s3.exceptions.ClientError:
            continue
        if since is None or obj["LastModified"] >= since:
            return obj["Body"].read(64 * 1024).decode(errors="replace"), obj["LastModified"]
    return None


def _forget_env(run_names: set[str]) -> None:
    """Delete retrain/<run>/env (the VM's .env: upload key, optional HF token) with every version: the bucket is versioned,
    and a plain delete would only hide it. The VM downloaded it at boot; nothing needs it afterwards."""
    for key in [f"retrain/{n}/{f}" for n in run_names for f in ("env", "meta.json")]:   # meta.json: see _meta
        try:
            listed = s3.list_object_versions(Bucket=BUCKET, Prefix=key)
        except s3.exceptions.ClientError:          # versions not listable: a plain delete is all that is possible
            s3.delete_object(Bucket=BUCKET, Key=key)
            continue
        for v in listed.get("Versions", []) + listed.get("DeleteMarkers", []):
            if v["Key"] == key:                    # nothing there: nothing is written (no stray delete marker)
                s3.delete_object(Bucket=BUCKET, Key=key, VersionId=v["VersionId"])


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


def _meta(run: str) -> dict:
    """retrain/<run>/meta.json, written at start: the VM list does not always return the labels the VM was created
    with (the console then showed no profile), so the run's profile / flavor / resume are kept in S3 as well."""
    for n in (run, run.replace("-", "_")):
        try:
            return json.loads(s3.get_object(Bucket=BUCKET, Key=f"retrain/{n}/meta.json")["Body"].read())
        except (s3.exceptions.ClientError, ValueError):
            continue
    return {}


def _describe(vm: dict, prefix: str = PREFIX) -> dict:
    labels = _labels(vm)
    run = labels.get("run") or run_of(prefix, vm.get("name", ""))
    meta = {} if labels.get("profile") else _meta(run)
    return {"id": vm.get("id"), "name": vm.get("name"), "status": vm.get("status"), "created_at": vm.get("created_at"),
            "run_name": meta.get("run") or run, "profile": labels.get("profile") or meta.get("profile"),
            "flavor": labels.get("flavor") or meta.get("flavor") or (vm.get("flavor") or {}).get("name"),
            "resume": labels.get("resume") == "1" or meta.get("resume") is True}


def _profiles() -> list[str]:
    """prod, smoke and the other profiles of the deployed code (base is not a run)."""
    names, token = set(), None
    while True:
        kw = {"Bucket": BUCKET, "Prefix": CONFIGS, **({"ContinuationToken": token} if token else {})}
        page = s3.list_objects_v2(**kw)
        for o in page.get("Contents", []):
            name = o["Key"][len(CONFIGS):]
            if name.endswith(".yaml") and "/" not in name:
                names.add(name[:-5])
        if not page.get("IsTruncated"):
            break
        token = page.get("NextContinuationToken")
    names -= {"base"}   # the shared settings, not a run
    return [*PROFILES, *sorted(n for n in names if n not in PROFILES and PROFILE_RE.match(n))]


def _resumable() -> list[dict]:
    """Runs that failed half way and kept their finished stages (handover/<run>/partial.tar, 14 days)."""
    out, token = [], None
    while True:
        kw = {"Bucket": BUCKET, "Prefix": "handover/", **({"ContinuationToken": token} if token else {})}
        page = s3.list_objects_v2(**kw)
        for o in page.get("Contents", []):
            parts = o["Key"].split("/")
            if len(parts) == 3 and parts[2] == "partial.tar" and RUN_RE.match(parts[1]):
                out.append({"run": parts[1], "bytes": o["Size"], "modified": o["LastModified"].isoformat()})
        if not page.get("IsTruncated"):
            break
        token = page.get("NextContinuationToken")
    return sorted(out, key=lambda r: r["modified"], reverse=True)


def _user_data(code_url: str, dataset_url: str, env_url: str, profile: str, run: str, overrides: list[str],
               partial_url: str | None) -> str:
    args = " ".join(shlex.quote(f"--set={o}") for o in overrides)
    resume = ""
    if partial_url:
        resume = ("# resume: the finished stages of the failed run, then the ladder continues from the first unfinished one\n"
                  "sudo -u ubuntu mkdir -p training/outputs\n"
                  f"for i in 1 2 3 4 5; do curl -fsSL {shlex.quote(partial_url)} | sudo -u ubuntu tar xf - -C training/outputs "
                  "&& break || sleep 20; done\n"
                  f"test -f training/outputs/{run}/report.json\n")
    report = (f"c=$?; [ -f deploy/hyperstack/report_failure.sh ] && sudo -u ubuntu bash deploy/hyperstack/report_failure.sh "
              f"{run} $c /var/log/argus-train.log")
    return f"""#!/bin/bash
# ARGUS scheduled training (cloud-init). Log: /var/log/argus-train.log
# No `set -x`: the presigned URLs below (code, dataset, the .env with the hand-over key) must never reach the console log.
exec > >(tee -a /var/log/argus-train.log) 2>&1
set -eu
mkdir -p /home/ubuntu/argus && cd /home/ubuntu/argus
# a setup error is reported to s3://<bucket>/handover/<run>/FAILED (as ubuntu: no root-owned files); the reaper then
# deletes this VM within 30 minutes. Training itself reports its own failures (train.sh).
trap '{report}' ERR
echo "[argus] downloading the code, the dataset and the .env"
for i in 1 2 3 4 5; do curl -fsSL '{code_url}' | tar xz && break || sleep 20; done
# the dataset (argus_sample_data/data): the trainer reads it from here, no credentials needed
mkdir -p argus_sample_data
for i in 1 2 3 4 5; do curl -fsSL '{dataset_url}' | tar xz -C argus_sample_data && break || sleep 20; done
test -f argus_sample_data/data/manifest.json
curl -fsSL '{env_url}' -o .env && chmod 600 .env
# Setup and training start only once cloud-init has finished: the image's own boot steps after this script (on
# Hyperstack: disabling nvidia-fabricmanager) reload systemd, and a reload cuts a running container off the GPU
# ("No CUDA GPUs are available" mid-run). They run in a unit of their own that lives as long as the training.
cat > .argus_train.sh <<'ARGUS_TRAIN'
#!/bin/bash
exec > >(tee -a /var/log/argus-train.log) 2>&1
set -eu
cd /home/ubuntu/argus
trap '{report}' ERR
cloud-init status --wait >/dev/null 2>&1 || true
systemctl is-system-running --wait >/dev/null 2>&1 || true   # every boot job done ("degraded" counts)
echo "[argus] cloud-init finished: setup, then training"
{resume}sudo -u ubuntu env PROFILE={profile} bash deploy/hyperstack/setup_vm.sh
sudo -u ubuntu env PROFILE={profile} RUN_NAME={run} FORCE=1{' RESUME=1' if partial_url else ''} bash deploy/hyperstack/train.sh{(' ' + args) if args else ''}
while sudo -u ubuntu tmux has-session -t train 2>/dev/null; do sleep 60; done
ARGUS_TRAIN
chown -R ubuntu:ubuntu /home/ubuntu/argus
if [ -d /run/systemd/system ] && command -v systemd-run >/dev/null; then
  systemd-run --unit=argus-train --collect -p KillMode=process bash /home/ubuntu/argus/.argus_train.sh
  echo "[argus] setup and training start when cloud-init has finished (systemd unit argus-train)"
else   # no systemd (the local rehearsal's VM stand-in, no cloud-init either): run it here; it reports its own failure
  bash /home/ubuntu/argus/.argus_train.sh || exit $?
fi
"""


def _check_start(event: dict) -> tuple[str, str, list[str], str, bool]:
    """-> (profile, run, overrides, flavor, resume), or raises ValueError with what is wrong."""
    profile, run = event.get("profile", "prod"), event.get("run_name") or ""
    if not isinstance(profile, str) or not PROFILE_RE.match(profile) or profile == "base":
        raise ValueError("profile: prod, smoke or a profile of the deployed code ")
    if not RUN_RE.match(run):
        raise ValueError("run_name: lower-case letters, digits, _ and - (2-63), e.g. argus_202612")
    overrides = event.get("overrides") or []
    if not isinstance(overrides, list) or not all(isinstance(o, str) for o in overrides):
        raise ValueError("overrides: a list of key=value")
    overrides = [o.strip() for o in overrides if o.strip()]
    bad = [o for o in overrides if not OVERRIDE_RE.match(o)]
    if bad or len(overrides) > MAX_OVERRIDES:
        raise ValueError(f"overrides: key=value with a dotted key (at most {MAX_OVERRIDES}): {bad[:3]}")
    flavor = event.get("flavor") or HS["flavor"]
    if flavor not in FLAVORS:
        raise ValueError(f"flavor: one of {', '.join(FLAVORS)} (Terraform variable hyperstack.flavors)")
    return profile, run, overrides, flavor, bool(event.get("resume"))


def start(event: dict) -> dict:
    try:
        profile, run, overrides, flavor, resume = _check_start(event)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if profile not in PROFILES and profile not in _profiles():
        return {"ok": False, "error": f"profile '{profile}' is not in the deployed code (deploy it first: ops.py deploy)"}
    if _exists(f"models/{run}/bundle.json"):
        return {"ok": False, "error": f"run {run} is already registered: choose another run name"}
    partial_key = f"handover/{run}/partial.tar"
    if resume and not _exists(partial_key):
        return {"ok": False, "error": f"nothing to resume: no {partial_key} (a failed run keeps it for 14 days)"}
    sec = _secret()
    api = _api(sec)
    running = api.vms(PREFIX) + api.vms(LAPTOP_PREFIX)
    if running:
        return {"ok": False, "error": f"a training VM is already running ({running[0].get('name')}): one at a time"}
    code_key = ssm.get_parameter(Name=CODE_PARAM)["Parameter"]["Value"]
    if code_key in ("", "none") or not _exists(code_key):
        return {"ok": False, "error": "no code tarball in S3 yet: run python deploy/ops.py deploy"}
    if not _exists(DATASET_KEY, DATA_BUCKET):
        return {"ok": False, "error": f"no dataset in s3://{DATA_BUCKET}/{DATASET_KEY} yet: run python deploy/ops.py dataset"}
    missing = [k for k in ("ARGUS_HANDOVER_KEY_ID", "ARGUS_HANDOVER_KEY_SECRET")
               if not sec.get(k)]   # HF_TOKEN is optional: the shipped profiles train ungated models only
    if missing:
        return {"ok": False, "error": f"the training secret lacks {', '.join(missing)}: run python deploy/ops.py secrets"}

    env = {k: sec[k] for k in VM_ENV_KEYS if sec.get(k)}
    env.update(ARGUS_MODEL_BUCKET=BUCKET, AWS_REGION=os.environ["AWS_REGION"], ARGUS_PROFILE=profile)
    env_key = f"retrain/{run}/env"
    s3.put_object(Bucket=BUCKET, Key=env_key, Body="".join(f"{k}={v}\n" for k, v in env.items()).encode())  # bucket default: the stack KMS key
    ttl = 6 * 3600
    code_url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": code_key}, ExpiresIn=ttl)
    dataset_url = s3.generate_presigned_url("get_object", Params={"Bucket": DATA_BUCKET, "Key": DATASET_KEY},
                                            ExpiresIn=ttl)
    env_url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": env_key}, ExpiresIn=ttl)
    partial_url = (s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": partial_key}, ExpiresIn=ttl)
                   if resume else None)

    api.ensure_environment(HS["environment"], HS["region"])
    if sec.get("HYPERSTACK_SSH_PUBLIC_KEY"):
        api.ensure_keypair(HS["keypair"], HS["environment"], sec["HYPERSTACK_SSH_PUBLIC_KEY"])
    name = vm_name(PREFIX, run)
    meta = {"run": run, "profile": profile, "flavor": flavor, "resume": bool(resume)}
    s3.put_object(Bucket=BUCKET, Key=f"retrain/{run}/meta.json", Body=json.dumps(meta).encode())
    labels =["argus", f"run={run}", f"profile={profile}", f"flavor={flavor}"] + (["resume=1"] if resume else [])
    vm = api.create_vm(name, HS["environment"], flavor, HS["image"], HS["keypair"],
                       user_data=_user_data(code_url, dataset_url, env_url, profile, run, overrides, partial_url), labels=labels)
    who = f"requested by {event.get('requested_by', '?')}, approved by {event.get('approved_by', '?')}"
    extra = (f" Overrides: {' '.join(overrides)}." if overrides else "") + (" Resumed from its finished stages." if resume else "")
    _notify(f"ARGUS training started: {run}", f"Profile {profile} on {flavor}, VM {name} ({vm.get('id')}), {who}. "
            f"Reason: {event.get('reason', '-')}.{extra} The VM is deleted when the bundle reaches S3 or after "
            f"{MAX_HOURS:.0f} h.")
    return {"ok": True, "vm_id": vm.get("id"), "vm_name": name, "status": vm.get("status"), "flavor": flavor}


def status(_event: dict) -> dict:
    return {"vms": [_describe(v) for v in _api(_secret()).vms(PREFIX)], "flavors": FLAVORS, "flavor": HS["flavor"],
            "profiles": _profiles(), "resumable": _resumable()}


def stop(event: dict) -> dict:
    api = _api(_secret())
    vm_id = event.get("vm_id")
    names = {str(v.get("id")): v.get("name") for v in api.vms(PREFIX)}
    if str(vm_id) not in names:
        return {"ok": False, "error": f"no training VM {vm_id}"}
    api.delete_vm(vm_id)
    run = run_of(PREFIX, names[str(vm_id)])
    _forget_env({run, run.replace("_", "-")})
    _notify(f"ARGUS training VM deleted: {names[str(vm_id)]}", f"Stopped by {event.get('requested_by', 'the console')}.")
    return {"ok": True}


def _reap_scheduled(api, vm: dict, now: datetime) -> dict | None:
    d = _describe(vm)
    run, created = d["run_name"], _created(vm)
    # without labels the run comes back from the VM name (every "-" read as "_"): try both spellings
    names = {run, run.replace("_", "-")}
    # only a bundle this VM uploaded (newer than the VM): a rejected hand-over or a registered run of the same name
    # from before (kept 14 days / for good) must not get a fresh VM of that name deleted at the next pass
    landed = _landed(names, created) is not None
    hours = (now - created).total_seconds() / 3600 if created else 0.0
    failed = (vm.get("status") or "").upper() == "ERROR"
    report = None if landed else _failure(names, created)
    if not (landed or failed or report is not None or hours > MAX_HOURS):
        return None
    api.delete_vm(vm["id"])
    _forget_env(names)
    if landed:
        why = "bundle uploaded"
    elif report is not None:
        code = re.search(r"^exit code: (\d+)", report[0], re.M)
        why = f"training failed (exit code {code.group(1) if code else '?'})"
    else:
        why = "VM in ERROR" if failed else f"over {MAX_HOURS:.0f} h (overrun guard)"
    detail = (f"\n\nThe VM's report (s3://{BUCKET}/handover/{run}/FAILED, kept 14 days):\n\n{report[0]}"
              if report is not None else "")
    _notify(f"ARGUS training VM deleted: {d['name']}", f"Run {run}: {why}.{detail}")
    return {"name": d["name"], "why": why}


def _reap_laptop(api, vm: dict, now: datetime) -> dict | None:
    """A VM an operator's machine drives: deleted only once its run is safe (or failed) and that machine has had
    LAPTOP_GRACE_HOURS to download it and delete the VM itself. Never by time alone, never when kept on purpose."""
    labels = _labels(vm)
    if labels.get("keep") == "1":
        return None
    d = _describe(vm, LAPTOP_PREFIX)
    run, created = d["run_name"], _created(vm)
    if not run or created is None:
        return None
    names = {run, run.replace("_", "-")}
    grace = timedelta(hours=LAPTOP_GRACE_HOURS)
    landed = _landed(names, created)
    failure = None if landed else _failure(names, created)
    if landed and now - landed >= grace:
        why = f"its run reached S3 {LAPTOP_GRACE_HOURS:g} h+ ago and the machine that started it did not delete it"
    elif failure and now - failure[1] >= grace:
        why = (f"its run failed {LAPTOP_GRACE_HOURS:g} h+ ago and the machine that started it did not delete it "
               f"(the finished stages: s3://{BUCKET}/handover/{run}/partial.tar, to resume)")
    else:
        hours = (now - created).total_seconds() / 3600
        if not landed and not failure and MAX_HOURS < hours <= MAX_HOURS + REAP_EVERY_H:
            _notify(f"ARGUS training VM still running: {d['name']}",
                    f"VM {d['name']} (run {run}) was started from an operator's machine {hours:.0f} h ago, and its run "
                    "is saved nowhere yet, so it is not deleted automatically. Check it on that machine "
                    "(python deploy/hyperstack/hs.py status | logs) or in the Hyperstack console: it bills until deleted.")
        return None
    api.delete_vm(vm["id"])
    _notify(f"ARGUS training VM deleted: {d['name']}", f"Run {run}: {why}.")
    return {"name": d["name"], "why": why}


def reap(_event: dict) -> dict:
    sec = _secret()
    if not sec.get("HYPERSTACK_API_KEY"):
        return {"ok": True, "deleted": []}
    api, now = _api(sec), datetime.now(timezone.utc)
    deleted = [r for r in [_reap_scheduled(api, vm, now) for vm in api.vms(PREFIX)]
               + [_reap_laptop(api, vm, now) for vm in api.vms(LAPTOP_PREFIX)] if r]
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
