"""The rehearsal's view from inside AWS: runs in the stream image (boto3 + httpx), against the emulator.

    python inside.py describe [family]   -> JSON: what a Fargate task (stream, mlflow) would get (env + resolved secrets,
                                            command) and the MLflow URL the registrar Lambda uses
    python inside.py prepare-training <code.tar.gz> <configs> <stand-in url>
                                         -> code tarball, profiles, training secret (as ops.py deploy / secrets) and
                                            the retrain Lambda pointed at the Hyperstack stand-in (rehearse.py training)
    python inside.py retrain <action>    -> invoke the retrain Lambda (status, reap) as its schedules do; JSON
    python inside.py handover-key        -> JSON: the models bucket and the upload-only hand-over key (never printed by
                                            the rehearsal: it reads this through a pipe)
    python inside.py registered <run> [s] -> waits until the registrar (triggered by the hand-over upload) wrote
                                            models/<run>/bundle.json; JSON {registered, seconds}
    python inside.py token               -> the app secret's ARGUS_SCORING_TOKEN := $REHEARSAL_SCORING_TOKEN (the token
                                            the local Fraud Model API accepts; on AWS the GPU host reads the same secret)
    python inside.py seed /data          -> the labelled holdout into the data bucket (as `ops.py dataset` does)
    python inside.py ingest [--force]    -> invoke the dataset Lambda (S3 -> RDS argus_data, as `ops.py dataset`
                                            does); prints its report as JSON. --report: only the report
    python inside.py subscribe           -> an SQS queue on the actions topic, to catch BLOCK alerts
    python inside.py block <rules.json>  -> one payment from a blocklisted device into the transactions stream
    python inside.py verify              -> PASS / FAIL for every check (exit 1 on any FAIL)
    python inside.py predestroy          -> what `ops.py down` does before `terraform destroy`: empty the Object Lock
                                            audit bucket (one archived decision written first, as Firehose would) and
                                            remove what the rehearsal itself added (the SQS queue)
    python inside.py gone                -> PASS / FAIL: after `terraform destroy`, nothing of the stack is left
AWS_ENDPOINT_URL points every boto3 client at the emulator; /work holds Terraform's plan (plan.json) and state.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import boto3
import httpx

REGION = os.environ.get("AWS_REGION", "ap-south-1")
WORK = Path("/work")
STREAM_URL = os.environ.get("REHEARSAL_STREAM_URL", "http://argus-aws-stream:8003")
QUEUE = "argus-rehearsal-actions"
# what the stream code calls on AWS (stream/argus_stream): each must be allowed by the task role (deploy/terraform)
CALLS_MADE = ["kinesis:PutRecords", "kinesis:GetRecords", "kinesis:GetShardIterator", "kinesis:ListShards",
              "kinesis:DescribeStreamSummary", "s3:ListBucket", "s3:GetObject", "sns:Publish", "cloudwatch:PutMetricData"]


def client(name: str):
    return boto3.client(name, region_name=REGION)


def state() -> dict:
    return json.loads((WORK / "state" / "terraform.tfstate").read_text())


def resources(kind: str) -> list[dict]:
    return [inst["attributes"] for r in state()["resources"] if r["type"] == kind and r["mode"] == "managed"
            for inst in r["instances"]]


def secret_value(value_from: str, cache: dict) -> str:
    """ECS `valueFrom` <secret arn>:<json key>:: -> the value, as ECS resolves it from Secrets Manager."""
    arn, key = value_from.rstrip(":").rsplit(":", 1)
    if arn not in cache:
        cache[arn] = json.loads(client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"])
    return cache[arn][key]


def describe(family: str = "stream", name: str = "") -> dict:
    """A task definition Terraform registered (stream, mlflow, console): its environment, its secrets resolved (as ECS
    does), its command; and where the registrar Lambda reaches MLflow (the Cloud Map name the MLflow task answers to).
    `name`: one container of a task with several (console: outputs-sync, platform, frontend); default the first."""
    td = next(t for t in resources("aws_ecs_task_definition") if t["family"].endswith(f"-{family}"))
    containers = json.loads(td["container_definitions"])
    container = next(c for c in containers if c["name"] == name) if name else containers[0]
    env = {e["name"]: e["value"] for e in container.get("environment", [])}
    cache: dict = {}
    for s in container.get("secrets", []):
        env[s["name"]] = secret_value(s["valueFrom"], cache)
    topic = next(t["arn"] for t in resources("aws_sns_topic") if t["name"].endswith("-fraud-actions"))
    return {"env": env, "topic": topic, "buckets": [b["bucket"] for b in resources("aws_s3_bucket")],
            "image": container["image"], "task_role": td["task_role_arn"], "command": container.get("command") or [],
            "mlflow_url": registrar_env().get("MLFLOW_URL", "")}


def function(suffix: str) -> dict:
    return next(f for f in resources("aws_lambda_function") if f["function_name"].endswith(f"-{suffix}"))


def prepare_training(code: str, configs: str, standin_url: str) -> None:
    """What a training VM started from the console needs, as `ops.py deploy` and `ops.py secrets` put it there: the code
    tarball (code/, the SSM code parameter) and the profiles (code/configs/), and the training secret (the upload-only
    key; the Hyperstack key - here the stand-in's, never a real one). Then the retrain Lambda is pointed at the
    Hyperstack stand-in (HYPERSTACK_API_URL, which only the rehearsal sets). Prints JSON, never a secret."""
    fn = function("retrain")
    env = (fn.get("environment") or [{}])[0].get("variables") or {}
    s3, bucket, key = client("s3"), env["MODEL_BUCKET"], "code/argus-rehearsal.tar.gz"
    s3.upload_file(code, bucket, key)
    profiles = sorted(Path(configs).glob("*.yaml"))
    for f in profiles:
        s3.upload_file(str(f), bucket, f"code/configs/{f.name}")
    client("ssm").put_parameter(Name=env["CODE_PARAM"], Value=key, Type="String", Overwrite=True)
    hk = handover_key()
    client("secretsmanager").put_secret_value(SecretId=env["TRAINING_SECRET"], SecretString=json.dumps({
        "HYPERSTACK_API_KEY": "rehearsal-stand-in", "ARGUS_HANDOVER_KEY_ID": hk["id"],
        "ARGUS_HANDOVER_KEY_SECRET": hk["secret"]}))
    lam = client("lambda")
    current = lam.get_function_configuration(FunctionName=fn["function_name"]).get("Environment", {}).get("Variables", {})
    lam.update_function_configuration(FunctionName=fn["function_name"],
                                      Environment={"Variables": {**current, "HYPERSTACK_API_URL": standin_url}})
    for _ in range(60):
        if lam.get_function_configuration(FunctionName=fn["function_name"]).get("LastUpdateStatus") in (
                None, "Successful"):
            break
        time.sleep(1)
    print(json.dumps({"bucket": bucket, "code": key, "profiles": [f.stem for f in profiles],
                      "function": fn["function_name"]}))


def invoke_retrain(action: str) -> None:
    """The retrain Lambda as its schedules call it (reap: every 30 minutes on AWS). Prints its answer as JSON."""
    r = client("lambda").invoke(FunctionName=function("retrain")["function_name"],
                                Payload=json.dumps({"action": action}).encode())
    print(json.dumps(json.loads(r["Payload"].read() or b"{}"), default=str))


def registrar_env() -> dict:
    fn = next(f for f in resources("aws_lambda_function") if f["function_name"].endswith("-registrar"))
    return ((fn.get("environment") or [{}])[0].get("variables")) or {}


def models_bucket() -> str:
    return next(b["bucket"] for b in resources("aws_s3_bucket") if "-models-" in b["bucket"])


def handover_key() -> dict:
    """What `ops.py handover-env` writes into .env for a training machine: the models bucket and the upload-only key
    (Terraform's aws_iam_access_key). For the rehearsal's `hs.py handover`; printed only into a captured pipe."""
    key = next(k for k in resources("aws_iam_access_key"))
    return {"bucket": models_bucket(), "id": key["id"], "secret": key["secret"]}


def wait_registered(run: str, seconds: int) -> None:
    """Until the registrar copied the run (models/<run>/bundle.json is written LAST): the S3 upload of the
    hand-over's bundle.json must have triggered it, nothing here invokes it. -> JSON {registered, seconds}."""
    s3, t0 = client("s3"), time.time()
    while time.time() - t0 < seconds:
        try:
            s3.head_object(Bucket=models_bucket(), Key=f"models/{run}/bundle.json")
            print(json.dumps({"registered": True, "seconds": round(time.time() - t0)}))
            return
        except Exception:  # noqa: BLE001 - not there yet
            time.sleep(5)
    print(json.dumps({"registered": False, "seconds": round(time.time() - t0)}))


def mlflow_versions(url: str, run: str) -> list[dict]:
    """The registered model versions the registrar created for <run> (MLflow REST, as the console reads them)."""
    r = httpx.get(f"{url}/api/2.0/mlflow/model-versions/search", params={"filter": "name='argus-fraud'"}, timeout=20)
    r.raise_for_status()
    out = []
    for v in r.json().get("model_versions", []):
        tags = {t["key"]: t["value"] for t in v.get("tags", [])}
        if tags.get("run") == run:
            out.append({"version": v.get("version"), "source": v.get("source"), "tags": tags})
    return out


SUMMARY_WINDOW_MIN = 60 * 24 * 7     # the stream API's widest window: a rehearsal's stack is new, so all of it is this one


def handover_checks(r: Report) -> None:
    """The hand-over flow `rehearse.py up` ran (/work/handover.json): a laptop run -> `hs.py handover` (upload-only key)
    -> S3 handover/ -> the registrar Lambda (triggered by the upload) -> models/<run>/ + MLflow -> the GPU host's model
    sync -> the API's bundle check -> the activation rule. Live state is read again here, so `verify` repeats them."""
    path = WORK / "handover.json"
    names = ("Hand-over: laptop run uploaded with the upload-only key (hs.py handover)",
             "Hand-over upload triggered the registrar (S3 event -> Lambda)",
             "Registered copy = the laptop's bundle (every file, size, sha256)",
             "Hand-over prefix emptied after registration",
             "Registered in MLflow (argus-fraud: run, status, source)",
             "GPU host model sync pulled the run (refresh.sh's own command)",
             "Pulled copy passes the API's bundle check (argus_ft.bundle --verify)",
             "Activation rule: only a candidate goes live (ops.py run_refusal)",
             "MLflow approval: the production alias -> GPU host promote() (refresh.sh)",
             "MLflow approval acts once (the alias did not move: nothing on the next pass)")
    h = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if not h.get("run"):
        for n in names:
            r.check(n, None, h.get("error") or "no hand-over recorded (rehearse.py up records it)")
        return
    run, laptop = h["run"], h.get("laptop_bundle") or {}
    r.check(names[0], h.get("upload_rc") == 0, f"{run}: exit {h.get('upload_rc')}, {len(laptop.get('files', []))} files "
            f"+ bundle.json, status {laptop.get('status')}")
    reg = h.get("registered") or {}
    r.check(names[1], reg.get("registered") is True, f"models/{run}/bundle.json after {reg.get('seconds')} s"
            if reg.get("registered") else f"not registered after {reg.get('seconds')} s")
    s3, bucket = client("s3"), models_bucket()
    have = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"models/{run}/"):
        for o in page.get("Contents", []):
            have[o["Key"][len(f"models/{run}/"):]] = o["Size"]
    want = {f["path"]: f for f in laptop.get("files", [])}
    wrong = sorted(p for p, f in want.items() if have.get(p) != f["bytes"])
    unsigned = sorted(p for p, f in want.items() if p in have and s3.head_object(
        Bucket=bucket, Key=f"models/{run}/{p}").get("Metadata", {}).get("sha256") != f["sha256"])
    extra = sorted(set(have) - set(want) - {"bundle.json"})
    r.check(names[2], bool(want) and not wrong and not unsigned and not extra and "bundle.json" in have,
            f"{len(want) - len(wrong)} of {len(want)} files, sha256 recorded on every copy"
            + (f"; WRONG {wrong[:3]}" if wrong else "") + (f"; SHA {unsigned[:3]}" if unsigned else "")
            + (f"; EXTRA {extra[:3]}" if extra else ""))
    left = s3.list_objects_v2(Bucket=bucket, Prefix=f"handover/{run}/").get("KeyCount", 0)
    r.check(names[3], left == 0, f"handover/{run}/: {left} object(s)")
    url = registrar_env().get("MLFLOW_URL", "")
    try:
        versions = mlflow_versions(url, run)
        good = [v for v in versions if v["tags"].get("status") == laptop.get("status")
                and v["source"] == f"s3://{bucket}/models/{run}"]
        r.check(names[4], bool(good), f"{url}: version {good[-1]['version']}, status {laptop.get('status')}" if good
                else f"{url}: {versions or 'no version for this run'}")
    except Exception as e:  # noqa: BLE001 - MLflow not reachable is a failed check, never a crash
        r.check(names[4], False, f"{url}: {type(e).__name__}: {e}"[:200])
    pull = h.get("pull") or {}
    r.check(names[5], pull.get("rc") == 0 and pull.get("same_bundle") is True,
            f"{pull.get('files')} files in outputs/{run}/, bundle.json identical to the laptop's: {pull.get('same_bundle')}")
    r.check(names[6], pull.get("verify_rc") == 0, (pull.get("verify_out") or "")[-160:])
    act = h.get("activation") or {}
    r.check(names[7], act.get("ok") is True, act.get("detail", ""))
    promotion_checks(r, h, names[8], names[9])


def registered_copy(run: str, files: list[dict]) -> tuple[bool, str]:
    """models/<run>/ holds exactly the uploaded bundle: every file with its size and its sha256 recorded on the copy."""
    s3, bucket = client("s3"), models_bucket()
    have = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"models/{run}/"):
        for o in page.get("Contents", []):
            have[o["Key"][len(f"models/{run}/"):]] = o["Size"]
    want = {f["path"]: f for f in files}
    wrong = sorted(p for p, f in want.items() if have.get(p) != f["bytes"])
    unsigned = sorted(p for p, f in want.items() if p in have and s3.head_object(
        Bucket=bucket, Key=f"models/{run}/{p}").get("Metadata", {}).get("sha256") != f["sha256"])
    extra = sorted(set(have) - set(want) - {"bundle.json"})
    return (bool(want) and not wrong and not unsigned and not extra and "bundle.json" in have,
            f"{len(want) - len(wrong)} of {len(want)} files, sha256 recorded on every copy"
            + (f"; WRONG {wrong[:3]}" if wrong else "") + (f"; SHA {unsigned[:3]}" if unsigned else "")
            + (f"; EXTRA {extra[:3]}" if extra else ""))


def console_promotion_checks(r: Report, t: dict) -> None:
    """The console's Promote (Registry page) and Activate (Scoring page), called as the buttons call them: a run that
    is not a candidate is refused, and neither SSM's active run nor MLflow's production alias moves."""
    name = "Console: Promote / Activate refuse a run that is not a candidate (SSM, MLflow unchanged)"
    calls = t.get("console_promotions") or []
    if not calls:
        r.check(name, None, "not run (rehearse.py training runs it)")
        return
    try:
        active = client("ssm").get_parameter(Name=t["active_param"])["Parameter"]["Value"]
    except Exception:  # noqa: BLE001 - never set: nothing went live
        active = "none"
    before, aliases = t.get("aliases_before") or {}, t.get("aliases_after") or {}
    r.check(name, promotions_refused(calls, active, before, aliases),
            "; ".join(f"{c['via']} {c['run']} ({c.get('status')}): HTTP {c.get('http')}" for c in calls)
            + f"; active run {active}; MLflow aliases {aliases or 'none'} (before the buttons: {before or 'none'})")


def promotions_refused(calls: list[dict], active: str, before: dict, after: dict) -> bool:
    """Every call on a run that is not a candidate was refused (409), SSM's active run is none of them, and MLflow's
    aliases are what they were before the buttons were pressed (`up`'s approval check may have set `production`
    already: the buttons must not move it, not find it absent)."""
    moved = [c for c in calls if c.get("status") != "candidate" and (c.get("http") != 409 or active == c.get("run"))]
    return bool(calls) and not moved and "error" not in after and after == before


def training_checks(r: Report) -> None:
    """Training started from the console (rehearse.py training, /work/training.json): console -> retrain Lambda ->
    Hyperstack (the stand-in API) -> the VM (the stand-in container runs the Lambda's cloud-init unchanged, on this
    machine's GPU) -> its upload with the upload-only key -> the registrar -> MLflow -> the console; the reaper."""
    path = WORK / "training.json"
    names = ("Console: Train on Hyperstack -> retrain Lambda -> Hyperstack API: one VM for the run",
             "The VM gets presigned code, dataset and .env (never the Hyperstack key)",
             "The VM trained the run (setup_vm.sh + train.sh from the Lambda's cloud-init)",
             "The VM's upload triggered the registrar (upload-only key, S3 event -> Lambda)",
             "Registered copy = the VM's bundle (every file, size, sha256)",
             "Registered in MLflow and shown by the console (Registry: argus-fraud)",
             "GPU host model sync + the API's bundle check on the VM's run",
             "Reaper deleted the VM once its bundle reached S3 (and the VM's .env)")
    t = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if not t.get("run"):
        for n in names:
            r.check(n, None, t.get("error") or "not run (rehearse.py training runs it, after `up --keep`)")
        console_promotion_checks(r, t)
        return
    run, start, vm = t["run"], t.get("start") or {}, t.get("vm") or {}
    r.check(names[0], start.get("ok") is True and len(t.get("created") or []) == 1,
            f"{start.get('vm_name') or start.get('error') or start}; labels {(t.get('created') or [{}])[0].get('labels')}")
    ud, env_keys = t.get("user_data") or "", vm.get("env_keys") or []
    r.check(names[1], all(x in ud for x in ("X-Amz-Signature", "argus-sample-data", f"retrain/{run}/env"))
            and "HYPERSTACK_API_KEY" not in env_keys and "rehearsal-stand-in" not in ud,
            f".env keys: {', '.join(env_keys) or 'none'}")
    r.check(names[2], vm.get("exit") == 0 and vm.get("finished") == 0,
            f"VM exit {vm.get('exit')}, train.sh exit {vm.get('finished')}, {vm.get('minutes')} min; "
            f"bundle status {vm.get('status')}")
    reg = t.get("registered") or {}
    r.check(names[3], reg.get("registered") is True, f"models/{run}/bundle.json after {reg.get('seconds')} s")
    ok, detail = registered_copy(run, vm.get("files") or [])
    r.check(names[4], ok, detail)
    try:
        versions = mlflow_versions(registrar_env().get("MLFLOW_URL", ""), run)
    except Exception as e:  # noqa: BLE001
        versions, detail = [], f"{type(e).__name__}: {e}"[:160]
    shown = [v for v in t.get("console_versions") or [] if v.get("run") == run]
    r.check(names[5], bool(versions) and bool(shown), f"MLflow versions {[v['version'] for v in versions]}; console "
            f"shows {[(v['version'], v.get('status')) for v in shown]}")
    pull = t.get("pull") or {}
    r.check(names[6], pull.get("rc") == 0 and pull.get("verify_rc") == 0 and pull.get("same_bundle") is True,
            f"{pull.get('files')} files; {(pull.get('verify_out') or '')[-120:]}")
    reaped = [d.get("name") for d in (t.get("reap") or {}).get("deleted") or []]
    env_left = client("s3").list_objects_v2(Bucket=models_bucket(), Prefix=f"retrain/{run}/").get("KeyCount", 0)
    r.check(names[7], start.get("vm_name") in reaped and not t.get("vms_after") and env_left == 0,
            f"deleted {reaped}; VMs left {t.get('vms_after')}; retrain/{run}/: {env_left} object(s)")
    console_promotion_checks(r, t)


def promotion_checks(r: Report, h: dict, acted: str, once: str) -> None:
    """The run's version got the "production" alias; the GPU host's promote() must make a candidate the active run
    (SSM) and refuse anything else, tagging the outcome on the version; its second pass must change nothing. The
    active run is read again from SSM here."""
    p = h.get("promotion") or {}
    if p.get("error") or "rc" not in p:
        for n in (acted, once):
            r.check(n, False if h.get("registered", {}).get("registered") else None, p.get("error") or "not run")
        return
    status, run = p.get("status"), h["run"]
    active = client("ssm").get_parameter(Name=f"/{PREFIX}/active-run")["Parameter"]["Value"]
    if status == "candidate":
        ok = active == run and p.get("tag", "").startswith("active since") and "promoted to production" in p.get("pass1", "")
    else:
        ok = active != run and p.get("tag", "").startswith("refused: status") and "refused" in p.get("pass1", "")
    r.check(acted, p.get("rc") == 0 and ok, f"version {p.get('version')} ({run}, status {status}): active run "
            f"{active}; MLflow tag 'promotion' = {p.get('tag') or '-'}")
    r.check(once, p.get("rc") == 0 and not p.get("pass2"), "second pass: " + (p.get("pass2") or "nothing to do"))


def scored_by(r: Report, sc: dict) -> None:
    """The decisions the stream got came from the handed-over run (the local API serves the same run that went through
    the hand-over; on AWS the GPU host serves its pulled copy)."""
    path = WORK / "handover.json"
    run = (json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}).get("run")
    active = sc.get("active_run")
    r.check("Decisions scored by the handed-over run", (active == run) if run and active else None,
            f"stream's scoring client: active run {active}, handed over: {run}")


def token() -> None:
    arn = next(x["arn"] for x in resources("aws_secretsmanager_secret") if x["name"].endswith("/app"))
    sm = client("secretsmanager")
    values = json.loads(sm.get_secret_value(SecretId=arn)["SecretString"])
    values["ARGUS_SCORING_TOKEN"] = os.environ["REHEARSAL_SCORING_TOKEN"]
    sm.put_secret_value(SecretId=arn, SecretString=json.dumps(values))
    print("app secret: ARGUS_SCORING_TOKEN set to the local Fraud Model API's token")


def seed(folder: str) -> None:
    env = describe()["env"]
    bucket, prefix = env["DATASET_URI"][len("s3://"):].split("/", 1)
    files = sorted(Path(folder).glob("*.parquet"))
    s3 = client("s3")
    for f in files:
        s3.upload_file(str(f), bucket, f"{prefix}{f.name}")
    print(f"seeded {len(files)} holdout files into s3://{bucket}/{prefix}")


def subscribe() -> None:
    sqs, sns = client("sqs"), client("sns")
    url = sqs.create_queue(QueueName=QUEUE)["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    sns.subscribe(TopicArn=describe()["topic"], Protocol="sqs", Endpoint=arn)
    print("subscribed", QUEUE, "to the actions topic")


def block(rules_path: str) -> None:
    """A payment from a blocklisted device: the hard rule BLOCKs it, so the SNS alert path runs."""
    device = json.loads(Path(rules_path).read_text())["blocked_devices"][0]
    env = describe()["env"]
    tx = {"event_id": f"rehearsal-{uuid.uuid4().hex[:12]}", "ts": time.time(), "source": "rehearsal", "fraud_label": 1,
          "request": {"transaction_id": f"TXREH{uuid.uuid4().hex[:8]}", "customer_id": "C_rehearsal",
                      "transaction_amount": 25000.0, "merchant_category": "electronics",
                      "transaction_time": datetime.now(timezone.utc).isoformat(), "device_id": device,
                      "customer_age": 30, "customer_location": {"lat": 18.52, "lon": 73.85, "city": "Pune"},
                      "merchant_location": {"lat": 28.61, "lon": 77.2, "city": "Delhi"}, "account_age": 12}}
    client("kinesis").put_record(StreamName=env["STREAM_TRANSACTIONS"], Data=json.dumps(tx).encode(), PartitionKey="C_rehearsal")
    print("sent one payment from blocklisted device", device)


# ------------------------------------------------------------------ verify
class Report:
    def __init__(self):
        self.rows: list[tuple[str, bool | None, str]] = []

    def check(self, name: str, ok: bool | None, detail: str = "") -> None:
        self.rows.append((name, ok, detail))

    def print(self) -> int:
        width = max(len(n) for n, _, _ in self.rows)
        for name, ok, detail in self.rows:
            mark = "PASS" if ok else "n/a " if ok is None else "FAIL"
            print(f"  {mark}  {name.ljust(width)}  {detail}")
        failed = [n for n, ok, _ in self.rows if ok is False]
        na = sum(ok is None for _, ok, _ in self.rows)
        print(f"\n{len(self.rows) - len(failed) - na} of {len(self.rows)} checks passed"
              + (f", {na} not applicable" if na else "") + (f"; FAILED: {', '.join(failed)}" if failed else ""))
        return 1 if failed else 0


def api_reached(sc: dict, url: str | None) -> tuple[bool | None, str]:
    """Did the task get answers from the Fraud Model API? Counted over the whole run (`scored`: valid replies), not
    the last call: on a small GPU the attack wave's burst passes the 300 ms budget and the last call may be a timeout
    (the fail-open rule decides it, FR-API-01) although the API answered everything before."""
    if not sc:
        return None, "the stream reports no scoring client"
    scored, errors = sc.get("scored") or 0, sc.get("errors") or 0
    return scored > 0, f"{url} -> {scored} scored, {errors} timeouts/errors, last: {sc.get('status')} ({sc.get('active_run')})"


KIT_TOP = ("manifest.json", "quality_report.json", "data_dictionary.json", "feature_catalogue.json", "rules_config.json",
           "DATA_CARD.md")


def ingest(action: str, force: bool) -> None:
    """The dataset Lambda, as `ops.py dataset` invokes it (one attempt, a read timeout past its own)."""
    from botocore.config import Config
    lam = boto3.client("lambda", region_name=REGION, config=Config(read_timeout=960, retries={"total_max_attempts": 1}))
    fn = next(f["FunctionName"] for f in lam.list_functions()["Functions"] if f["FunctionName"].endswith("-dataset"))
    r = lam.invoke(FunctionName=fn, Payload=json.dumps({"action": action, "force": force}).encode())
    print(json.dumps(json.loads(r["Payload"].read() or b"{}")))


def database_checks(r: Report, lam) -> None:
    """The dataset in the database (the dataset Lambda -> RDS argus_data, sql/argus_dataset.sql): loaded, a repeat
    ingest adds nothing, a forced re-ingest reloads everything, and the report the console reads now. /work/ingests.json:
    the three ingests `rehearse.py up` ran, in order."""
    path = WORK / "ingests.json"
    runs = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    total = lambda rep: sum(t["expected"] for t in rep.get("tables", []))  # noqa: E731
    last = lambda rep: (rep.get("runs") or [{}])[0]  # noqa: E731
    if len(runs) == 3:
        first, again, forced = runs
        r.check("Dataset loaded into the database (dataset Lambda -> RDS argus_data)",
                first.get("ok") is True and last(first).get("rows_loaded") == total(first),
                f"{len(first.get('tables', []))} tables, {last(first).get('rows_loaded')} of {total(first)} rows, "
                f"{sum(c['violations'] == 0 for c in first.get('checks', []))} of {len(first.get('checks', []))} "
                f"data-quality checks at 0" + (f"; {first.get('error')}" if first.get("error") else ""))
        r.check("A second ingest keeps the rows (nothing added twice)",
                again.get("ok") is True and last(again).get("rows_loaded") == 0 and last(again).get("mode") == "load",
                f"{last(again).get('rows_loaded')} rows added, mode {last(again).get('mode')}")
        r.check("Re-ingest (--force) reloads every table",
                forced.get("ok") is True and last(forced).get("mode") == "reload"
                and last(forced).get("rows_loaded") == total(forced),
                f"mode {last(forced).get('mode')}, {last(forced).get('rows_loaded')} rows")
    else:
        for name in ("Dataset loaded into the database (dataset Lambda -> RDS argus_data)",
                     "A second ingest keeps the rows (nothing added twice)", "Re-ingest (--force) reloads every table"):
            r.check(name, None, "no ingests recorded (rehearse.py up records them)")
    fn = next((f["FunctionName"] for f in lam.list_functions()["Functions"] if f["FunctionName"].endswith("-dataset")), "")
    rep = json.loads(lam.invoke(FunctionName=fn, Payload=b'{"action": "report"}')["Payload"].read() or b"{}") \
        if fn else {}
    r.check("Database report (what the console's Dataset page reads)", rep.get("ok") is True,
            f"{fn}: " + (f"{sum(t['rows'] or 0 for t in rep.get('tables', [])):,} rows in {len(rep.get('tables', []))} "
                         f"tables, {len(rep.get('runs', []))} ingests logged" if rep.get("tables") else
                         str(rep.get("error") or rep)[:200]))


def dataset_checks(r: Report, lam, bucket: str) -> None:
    """The dataset ops.py deploy put into the data bucket (argus_sample_data/ingest.py) is complete, and the retrain
    Lambda (training VMs) points at its archive. /kit: argus_sample_data/data of the checkout, read-only."""
    kit = Path("/kit")
    if not (kit / "manifest.json").is_file():
        r.check("Dataset in the data bucket, as in argus_sample_data", None, "no /kit mount")
        return
    man = json.loads((kit / "manifest.json").read_text(encoding="utf-8"))
    names = ({s["path"] for s in man["tables"]} | {f["path"] for f in man["files"]}
             | {n for n in KIT_TOP if (kit / n).is_file()})
    pre = f"dataset/{man['version']}/data/"
    have = {o["Key"]: o["Size"] for page in client("s3").get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix="dataset/") for o in page.get("Contents", [])}
    wrong = sorted(n for n in names if have.get(pre + n) != (kit / n).stat().st_size)
    r.check("Dataset in the data bucket, as in argus_sample_data", not wrong and bool(names),
            f"s3://{bucket}/{pre}: {len(names) - len(wrong)} of {len(names)} files"
            + (f"; MISSING / WRONG SIZE {wrong[:3]}" if wrong else ""))
    fn = next((f["FunctionName"] for f in lam.list_functions()["Functions"] if f["FunctionName"].endswith("-retrain")), "")
    env = lam.get_function_configuration(FunctionName=fn).get("Environment", {}).get("Variables", {}) if fn else {}
    key = env.get("DATASET_KEY", "")
    r.check("Training VMs get the dataset archive (retrain Lambda -> data bucket)",
            env.get("DATA_BUCKET") == bucket and key in have, f"s3://{env.get('DATA_BUCKET')}/{key}"
            + ("" if key in have else ": MISSING"))


def verify() -> int:
    r = Report()
    d = describe()
    env = d["env"]
    plan = json.loads((WORK / "plan.json").read_text())
    planned = [x for x in plan["resource_changes"] if x["mode"] == "managed"]
    applied = {f"{x['type']}.{x['name']}" for x in state()["resources"] if x["mode"] == "managed"}
    missing = sorted({f"{x['type']}.{x['name']}" for x in planned} - applied)
    r.check("Terraform applied the whole stack", not missing,
            f"{sum(len(x['instances']) for x in state()['resources'] if x['mode'] == 'managed')} of {len(planned)} resources"
            + (f"; MISSING {missing}" if missing else ""))
    drift = json.loads((WORK / "drift.json").read_text())
    r.check("A second terraform plan changes nothing", not drift, "no perpetual diff" if not drift else f"{drift}")
    planned_of = lambda kind, key: {x["change"]["after"][key] for x in planned if x["type"] == kind}  # noqa: E731

    cw = client("cloudwatch")
    alarm_names = planned_of("aws_cloudwatch_metric_alarm", "alarm_name")
    found = {a["AlarmName"] for page in cw.get_paginator("describe_alarms").paginate(
        AlarmTypes=["MetricAlarm"]) for a in page["MetricAlarms"]}
    r.check("CloudWatch alarms exist", bool(alarm_names) and alarm_names <= found,
            f"{len(alarm_names & found)} of {len(alarm_names)}" + (f"; MISSING {sorted(alarm_names - found)}" if alarm_names - found else ""))
    dashboards = planned_of("aws_cloudwatch_dashboard", "dashboard_name")
    have = {d["DashboardName"] for d in cw.list_dashboards()["DashboardEntries"]}
    r.check("CloudWatch dashboard exists", bool(dashboards) and dashboards <= have, ", ".join(sorted(dashboards)))
    schedules = planned_of("aws_scheduler_schedule", "name")
    have = {x["Name"] for x in client("scheduler").list_schedules()["Schedules"]}
    r.check("Schedules exist (weekly report, retrain, reaper)", bool(schedules) and schedules <= have,
            ", ".join(sorted(schedules)) + (f"; MISSING {sorted(schedules - have)}" if schedules - have else ""))

    from botocore.config import Config
    lam = boto3.client("lambda", region_name=REGION, config=Config(read_timeout=300))  # a cold start pulls the runtime
    models = next(b for b in d["buckets"] if "-models-" in b)    # <name>-models-<account> (modules/storage)
    notes = client("s3").get_bucket_notification_configuration(Bucket=models).get("LambdaFunctionConfigurations", [])
    r.check("Hand-over upload triggers the registrar (S3 -> Lambda)",
            any(n["LambdaFunctionArn"].endswith("-registrar") for n in notes), f"{models}: {len(notes)} trigger(s)")
    dataset_checks(r, lam, next(b for b in d["buckets"] if "-data-" in b))
    database_checks(r, lam)
    handover_checks(r)
    training_checks(r)
    fn = next(f["FunctionName"] for f in lam.list_functions()["Functions"] if f["FunctionName"].endswith("-weekly-report"))
    out = lam.invoke(FunctionName=fn, Payload=b"{}")
    body = json.loads(out["Payload"].read() or b"{}")
    r.check("A Lambda runs: the weekly report (CloudWatch -> S3, SNS)", not out.get("FunctionError") and body.get("ok") is True,
            body.get("key") or str(body)[:200])

    kin = client("kinesis")
    for key in ("STREAM_TRANSACTIONS", "STREAM_DECISIONS"):
        s = kin.describe_stream_summary(StreamName=env[key])["StreamDescriptionSummary"]
        r.check(f"Kinesis {key.split('_')[1].lower()} stream", s["StreamStatus"] == "ACTIVE", env[key])
    # the capacity Terraform was given (kinesis_mode / kinesis_shards, README 16b), as the emulator built it
    for want in resources("aws_kinesis_stream"):
        s = kin.describe_stream_summary(StreamName=want["name"])["StreamDescriptionSummary"]
        mode = (want.get("stream_mode_details") or [{}])[0].get("stream_mode", "PROVISIONED")
        got = s.get("StreamModeDetails", {}).get("StreamMode", "PROVISIONED")
        shards = s.get("OpenShardCount")
        ok = got == mode and (mode == "ON_DEMAND" or shards == want.get("shard_count"))
        r.check(f"Kinesis capacity as configured: {want['name'].rsplit('-', 1)[-1]}", ok,
                f"{got}, {shards} open shard(s) (Terraform: {mode}"
                + (f", {want.get('shard_count')})" if mode != "ON_DEMAND" else ")"))

    fh = client("firehose")
    name = fh.list_delivery_streams()["DeliveryStreamNames"][0]
    desc = fh.describe_delivery_stream(DeliveryStreamName=name)["DeliveryStreamDescription"]
    src = desc.get("Source", {}).get("KinesisStreamSourceDescription", {}).get("KinesisStreamARN", "")
    dest = desc["Destinations"][0].get("ExtendedS3DestinationDescription", {}).get("BucketARN", "")
    r.check("Firehose: decisions stream -> S3 audit bucket", src.endswith(f"/{env['STREAM_DECISIONS']}") and "audit" in dest,
            f"{src.rsplit('/', 1)[-1]} -> {dest.rsplit(':', 1)[-1]} (delivery itself: not emulated)")

    families = sorted(t["family"].rsplit("-", 1)[-1] for t in resources("aws_ecs_task_definition"))
    r.check("Task definitions: stream, console, mlflow", {"stream", "console", "mlflow"} <= set(families),
            ", ".join(families))
    r.check("Secrets from Secrets Manager (scoring token, control key)", bool(env.get("ARGUS_SCORING_TOKEN")) and len(env.get("CONTROL_API_KEY", "")) >= 32,
            "resolved the way ECS injects them")

    http = httpx.Client(base_url=STREAM_URL, timeout=10, headers={"X-Control-Key": env["CONTROL_API_KEY"]})
    st = http.get("/live/api/state").json()
    r.check("Stream task (from the task definition) consumes Kinesis", st["stream"] == "connected" and st["consumed"] > 0,
            f"{st['consumed']} transactions, {st['errors']} errors")
    r.check("Stream errors / dead letters", st["errors"] == 0 and st.get("dead_letters", 0) == 0,
            f"{st['errors']} errors, {st.get('dead_letters', 0)} dead letters")
    sc = st.get("scoring") or {}
    r.check("Fraud Model API reached from the task", *api_reached(sc, env.get("SCORING_URL")))
    scored_by(r, sc)
    kv = (st.get("kinesis") or {}).get("transactions") or {}
    lanes = [x for x in kv.get("shards", []) if x.get("open")]
    r.check("Live stream page: the task's per-shard view (the animated flow's lanes)",
            bool(lanes) and sum(x.get("records", 0) for x in kv.get("shards", [])) > 0,
            f"{len(lanes)} open shard(s), {sum(x.get('records', 0) for x in kv.get('shards', []))} records read")

    # the whole rehearsal, not the last hour: `training` runs these checks again an hour or more after the stream ran
    summ = http.get("/live/api/summary", params={"minutes": SUMMARY_WINDOW_MIN}).json()
    sources = {g["key"] for g in summ.get("by_source", [])}
    r.check("Holdout replay from the S3 data bucket", "holdout" in sources if env.get("PRODUCER_SOURCE") in ("holdout", "mix") else None,
            f"sources seen: {sorted(s for s in sources if s)}")

    it = kin.get_shard_iterator(StreamName=env["STREAM_DECISIONS"], ShardId=kin.list_shards(StreamName=env["STREAM_DECISIONS"])["Shards"][0]["ShardId"],
                                ShardIteratorType="TRIM_HORIZON")["ShardIterator"]
    n = 0
    for _ in range(20):
        resp = kin.get_records(ShardIterator=it, Limit=1000)
        n += len(resp["Records"])
        it = resp.get("NextShardIterator")
        if not resp["Records"] or not it:
            break
    r.check("Decisions published to the decisions stream", n >= st["consumed"] > 0, f"{n} records")

    sqs = client("sqs")
    url = sqs.get_queue_url(QueueName=QUEUE)["QueueUrl"]
    msgs = []
    for _ in range(5):
        # VisibilityTimeout=0: only look, so `verify` can run again and still see the alert
        msgs += sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=2,
                                    VisibilityTimeout=0).get("Messages", [])
        if msgs:
            break
    blocks = [json.loads(json.loads(m["Body"])["Message"]) for m in msgs]
    r.check("BLOCK alert published to SNS", any(b.get("action") == "BLOCK_AND_ALERT" for b in blocks),
            f"{len(blocks)} message(s) on the actions topic")

    ns = env["CW_NAMESPACE"]
    published = {m["MetricName"] for m in cw.list_metrics(Namespace=ns).get("Metrics", [])}
    r.check("Stream metrics in CloudWatch", {"Transactions", "Blocked", "FailOpen"} <= published,
            f"{ns}: {', '.join(sorted(published))}")
    alarms = [x["change"]["after"] for x in planned if x["type"] == "aws_cloudwatch_metric_alarm"]
    # the stream's own alarms (the scoring ones - LiveModel, DriftPSIMax - come from the GPU host, not emulated)
    ours = [a for a in alarms if a.get("namespace") == ns and (a.get("dimensions") or {}).get("Service") == "stream"]
    unknown = sorted({a["metric_name"] for a in ours} - published - {"ApiLatency"} if published else set())
    r.check("Every stream alarm watches a metric the stream publishes", bool(ours) and not unknown,
            f"{len(ours)} alarms on {ns}" + (f"; never published: {unknown}" if unknown else ""))

    iam = client("iam")
    role = d["task_role"].rsplit("/", 1)[-1]
    allowed: set[str] = set()
    for pol in iam.list_role_policies(RoleName=role)["PolicyNames"]:
        doc = iam.get_role_policy(RoleName=role, PolicyName=pol)["PolicyDocument"]
        doc = json.loads(doc) if isinstance(doc, str) else doc
        for stmt in doc["Statement"]:
            if stmt.get("Effect") == "Allow":
                acts = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
                allowed |= set(acts)
    denied = [c for c in CALLS_MADE if c not in allowed and f"{c.split(':')[0]}:*" not in allowed]
    r.check("Task role allows every AWS call the stream makes", not denied,
            "kinesis, s3, sns, cloudwatch" + (f"; MISSING {denied}" if denied else ""))
    return r.print()


# ------------------------------------------------------------------ destroy
PREFIX = os.environ.get("REHEARSAL_PREFIX", "argus-local")      # the names Terraform gives this stack (STACK_PREFIX)
ARCHIVED = "decisions/rehearsal/archived.json"
# what Floci leaves that AWS would not create: the emulated RDS writes a MySQL-style ".../error" log group although the
# stack exports no database logs (modules/database has no enabled_cloudwatch_logs_exports; a test keeps it that way)
EMULATOR_LEFTOVERS = (lambda name: name.startswith(f"/aws/rds/instance/{PREFIX}-") and name.endswith("/error"),)


def empty_versions(bucket: str) -> list:
    """Every object version and delete marker, bypassing GOVERNANCE retention: `ops.py empty_bucket`, in boto3.
    -> the errors (a COMPLIANCE lock cannot be bypassed)."""
    s3, errors = client("s3"), []
    while True:
        page = s3.list_object_versions(Bucket=bucket, MaxKeys=1000)
        objs = [{"Key": o["Key"], "VersionId": o["VersionId"]}
                for o in (page.get("Versions") or []) + (page.get("DeleteMarkers") or [])]
        if not objs:
            return errors
        errors = s3.delete_objects(Bucket=bucket, BypassGovernanceRetention=True,
                                   Delete={"Objects": objs, "Quiet": True}).get("Errors") or []
        if errors:
            return errors


def predestroy() -> int:
    """Before `terraform destroy`, as `ops.py down`: the audit bucket is emptied (force_destroy cannot remove locked
    objects). Firehose does not deliver on the emulator, so one decision file is archived first, under the bucket's
    default retention. Training VMs (ops.py stop_training_vms) cannot exist here: the retrain Lambda is never run."""
    audit = next(b["bucket"] for b in resources("aws_s3_bucket") if "-audit-" in b["bucket"])
    s3 = client("s3")
    version = s3.put_object(Bucket=audit, Key=ARCHIVED, Body=b'{"decision": "BLOCK"}').get("VersionId")
    try:
        s3.delete_object(Bucket=audit, Key=ARCHIVED, VersionId=version)
        locked = "not enforced by the emulator (AWS refuses this delete)"
    except Exception as e:  # noqa: BLE001 - AccessDenied: the lock holds
        locked = f"held ({type(e).__name__})"
    print(f"archived s3://{audit}/{ARCHIVED}; Object Lock without the bypass: {locked}")
    errors = empty_versions(audit)
    left = s3.list_object_versions(Bucket=audit).get("Versions") or []
    print(f"audit bucket emptied with the GOVERNANCE bypass: {len(left)} version(s) left"
          + (f"; errors {errors[:1]}" if errors else ""))
    sqs = client("sqs")
    for url in sqs.list_queues(QueueNamePrefix=QUEUE).get("QueueUrls") or []:
        sqs.delete_queue(QueueUrl=url)
        print("removed the rehearsal's queue", QUEUE)
    return 1 if left or errors else 0


def gone() -> int:
    """After `terraform destroy`: the state is empty and no service lists anything named after this stack."""
    r = Report()
    left = [f"{x['type']}.{x['name']}" for x in state()["resources"] if x["mode"] == "managed"]
    r.check("Terraform state is empty", not left, "0 resources" if not left else f"LEFT {left[:8]}")

    def none_left(name: str, listing) -> None:
        try:
            found = sorted({x for x in listing() if PREFIX in x or QUEUE in x})
        except Exception as e:  # noqa: BLE001 - a listing the emulator does not offer is reported, never passed
            r.check(f"{name}: none left", None, f"not listable on the emulator ({type(e).__name__})")
            return
        emulator = [x for x in found if any(f(x) for f in EMULATOR_LEFTOVERS)]
        found = [x for x in found if x not in emulator]
        r.check(f"{name}: none left", not found, ("none" if not found else f"LEFT {found[:5]}")
                + (f" (emulator only, not created on AWS: {emulator})" if emulator else ""))

    c = client
    none_left("S3 buckets", lambda: [b["Name"] for b in c("s3").list_buckets()["Buckets"]])
    none_left("Kinesis streams", lambda: c("kinesis").list_streams()["StreamNames"])
    none_left("Firehose", lambda: c("firehose").list_delivery_streams()["DeliveryStreamNames"])
    none_left("Lambda functions", lambda: [f["FunctionName"] for f in c("lambda").list_functions()["Functions"]])
    none_left("SNS topics", lambda: [t["TopicArn"] for t in c("sns").list_topics()["Topics"]])
    none_left("SQS queues", lambda: c("sqs").list_queues().get("QueueUrls") or [])
    none_left("Secrets", lambda: [x["Name"] for x in c("secretsmanager").list_secrets()["SecretList"]])
    none_left("ECS clusters", lambda: c("ecs").list_clusters()["clusterArns"])
    none_left("ECR repositories", lambda: [x["repositoryName"] for x in c("ecr").describe_repositories()["repositories"]])
    none_left("RDS databases", lambda: [x["DBInstanceIdentifier"] for x in c("rds").describe_db_instances()["DBInstances"]])
    none_left("CloudWatch alarms", lambda: [a["AlarmName"] for a in c("cloudwatch").describe_alarms()["MetricAlarms"]])
    none_left("CloudWatch dashboards", lambda: [d["DashboardName"] for d in c("cloudwatch").list_dashboards()["DashboardEntries"]])
    none_left("Log groups", lambda: [g["logGroupName"] for g in c("logs").describe_log_groups()["logGroups"]])
    none_left("Schedules", lambda: [x["Name"] for x in c("scheduler").list_schedules()["Schedules"]])
    none_left("SSM parameters", lambda: [x["Name"] for x in c("ssm").describe_parameters()["Parameters"]])
    none_left("IAM roles", lambda: [x["RoleName"] for x in c("iam").list_roles()["Roles"]])
    none_left("Load balancers", lambda: [x["LoadBalancerName"] for x in c("elbv2").describe_load_balancers()["LoadBalancers"]])
    none_left("KMS aliases", lambda: [x["AliasName"] for x in c("kms").list_aliases()["Aliases"]])
    none_left("VPCs", lambda: [t["Value"] for v in c("ec2").describe_vpcs()["Vpcs"] for t in v.get("Tags") or []
                               if t["Key"] in ("Name", "Project")])
    return r.print()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "verify"
    if cmd == "describe":
        print(json.dumps(describe(sys.argv[2] if len(sys.argv) > 2 else "stream", sys.argv[3] if len(sys.argv) > 3 else "")))
    elif cmd == "prepare-training":
        prepare_training(sys.argv[2], sys.argv[3], sys.argv[4])
    elif cmd == "retrain":
        invoke_retrain(sys.argv[2])
    elif cmd == "handover-key":
        print(json.dumps(handover_key()))
    elif cmd == "registered":
        wait_registered(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 900)
    elif cmd == "token":
        token()
    elif cmd == "seed":
        seed(sys.argv[2])
    elif cmd == "ingest":
        ingest("report" if "--report" in sys.argv else "ingest", "--force" in sys.argv)
    elif cmd == "subscribe":
        subscribe()
    elif cmd == "block":
        block(sys.argv[2])
    elif cmd == "predestroy":
        sys.exit(predestroy())
    elif cmd == "gone":
        sys.exit(gone())
    else:
        sys.exit(verify())
