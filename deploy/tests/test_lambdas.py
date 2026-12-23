"""The Lambda functions (deploy/terraform/modules/functions/src) against Floci: real S3, SNS, SSM, Secrets Manager and CloudWatch
calls (fixture `floci`, conftest.py). The registrar's checksum gate and copy order, the retrain function's refusals
and VM naming (the Hyperstack API is a stand-in: it is not AWS), the weekly report, and one function deployed to and
invoked on Floci's Lambda service."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

LAMBDA = Path(__file__).resolve().parents[1] / "terraform" / "modules" / "functions" / "src"
DEPLOY = Path(__file__).resolve().parents[1]


def module(name: str) -> str:
    """deploy/terraform/modules/<name>/main.tf"""
    return (DEPLOY / "terraform" / "modules" / name / "main.tf").read_text(encoding="utf-8")
HYPERSTACK = DEPLOY / "hyperstack"


def load(name):
    """A fresh copy of the function module: its boto3 clients are created at import, on the emulator."""
    spec = importlib.util.spec_from_file_location(f"lambda_{name}", LAMBDA / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Recorder:
    """The function's real S3 client (on Floci), with the keys it copied to, in order: the copy ORDER is the
    property under test (bundle.json last), which S3 itself does not record."""

    def __init__(self, client):
        self._c, self.copies = client, []

    def copy(self, src, bucket, key, **kw):
        self.copies.append(key)
        return self._c.copy(src, bucket, key, **kw)

    def copy_object(self, **kw):
        self.copies.append(kw["Key"])
        return self._c.copy_object(**kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


@pytest.fixture
def aws(floci, monkeypatch):
    """A models bucket, a data bucket with the dataset archive, an alerts topic (read through SQS), the training secret
    and the code parameter."""
    bucket, data = floci.bucket("argus-models"), floci.bucket("argus-data")
    floci.put(data, "dataset/argus-sample-data.tar.gz", b"tgz")
    topic, queue = floci.topic()
    sm, ssm = floci.client("secretsmanager"), floci.client("ssm")
    secret = sm.create_secret(Name=floci.name("argus-training"), SecretString=json.dumps({
        "HYPERSTACK_API_KEY": "hs-key", "HF_TOKEN": "h",
        "ARGUS_HANDOVER_KEY_ID": "id", "ARGUS_HANDOVER_KEY_SECRET": "sec"}))["ARN"]
    param = "/" + floci.name("argus") + "/code"
    ssm.put_parameter(Name=param, Value="code/argus-abc.tar.gz", Type="String")
    floci.put(bucket, "code/argus-abc.tar.gz", b"tgz")
    floci.on_cleanup(lambda: sm.delete_secret(SecretId=secret, ForceDeleteWithoutRecovery=True))
    floci.on_cleanup(lambda: ssm.delete_parameter(Name=param))
    for k, v in {"MODEL_BUCKET": bucket, "TRAINING_SECRET": secret, "CODE_PARAM": param, "ALERTS_TOPIC": topic,
                 "DATA_BUCKET": data, "DATASET_KEY": "dataset/argus-sample-data.tar.gz",
                 "MLFLOW_URL": "",
                 "HYPERSTACK": json.dumps({"region": "CANADA-1", "flavor": "n3-A100x1", "flavors": ["n3-A100x2"], "image": "img",
                                           "environment": "argus", "keypair": "argus-operator"})}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.syspath_prepend(str(HYPERSTACK))
    floci.models, floci.data, floci.queue = bucket, data, queue
    return floci


def handover(aws, run, files: dict[str, bytes], status="candidate", tamper=None):
    entries = []
    for path, body in files.items():
        aws.put(aws.models, f"handover/{run}/{path}", body)
        entries.append({"path": path, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
    if tamper:
        aws.put(aws.models, f"handover/{run}/{tamper}", b"tampered")
    aws.put(aws.models, f"handover/{run}/bundle.json", json.dumps({"run": run, "status": status, "files": entries}).encode())


def registrar(aws):
    reg = load("registrar")
    reg.s3 = Recorder(reg.s3)
    return reg


# ------------------------------------------------------------------ registrar
def test_registrar_verifies_copies_bundle_json_last_and_cleans_the_handover(aws):
    reg = registrar(aws)
    handover(aws, "argus_x", {"report.json": b"{}", "scorer_student/fp8/model.safetensors": b"w" * 5000})
    out = reg.handler({"Records": [{"s3": {"object": {"key": "handover/argus_x/bundle.json"}}}]}, None)
    assert out["results"][0]["ok"]
    assert reg.s3.copies[-1] == "models/argus_x/bundle.json"                       # the GPU host serves only after it
    assert aws.body(aws.models, "models/argus_x/scorer_student/fp8/model.safetensors") == b"w" * 5000
    head = aws.client("s3").head_object(Bucket=aws.models, Key="models/argus_x/scorer_student/fp8/model.safetensors")
    assert head["Metadata"]["sha256"] == hashlib.sha256(b"w" * 5000).hexdigest()  # a retry skips it by this
    assert aws.keys(aws.models, "handover/") == []
    assert "registered" in aws.messages(aws.queue)[-1]["Subject"]


def test_registrar_rejects_a_changed_file_and_copies_no_bundle_json(aws):
    reg = registrar(aws)
    handover(aws, "argus_y", {"report.json": b"{}", "model.bin": b"abc"}, tamper="model.bin")
    out = reg.handler({"run": "argus_y"}, None)
    assert not out["results"][0]["ok"] and "model.bin" in out["results"][0]["error"]
    assert "models/argus_y/bundle.json" not in aws.keys(aws.models)
    assert "handover/argus_y/bundle.json" in aws.keys(aws.models)
    assert "REJECTED" in aws.messages(aws.queue)[-1]["Subject"]


def test_registrar_refuses_paths_outside_the_run(aws):
    reg = registrar(aws)
    aws.put(aws.models, "handover/argus_z/bundle.json", json.dumps({"run": "argus_z", "status": "candidate", "files": [
        {"path": "../models/other/x", "bytes": 1, "sha256": "0" * 64}]}).encode())
    assert not reg.handler({"run": "argus_z"}, None)["results"][0]["ok"]
    assert aws.keys(aws.models, "models/") == []


def test_registrar_keeps_the_handover_when_mlflow_fails_so_it_can_register_again(aws, monkeypatch):
    """Bug: on an MLflow error the registrar deleted handover/<run>/ anyway, so the re-run it advised could not read
    bundle.json and the run stayed copied but never registered (no Promote button)."""
    reg = registrar(aws)
    handover(aws, "argus_m", {"report.json": b"{}", "a.bin": b"1"})

    def down(run, bundle):
        raise RuntimeError("MLflow registered-models/create: <urlopen error timed out>")
    monkeypatch.setattr(reg, "_register", down)
    out = reg.handler({"run": "argus_m"}, None)["results"][0]
    assert not out["ok"] and "MLflow" in out["error"]
    assert "handover/argus_m/bundle.json" in aws.keys(aws.models, "handover/")         # kept for the retry
    assert "NOT registered" in aws.messages(aws.queue)[-1]["Subject"]
    monkeypatch.setattr(reg, "_register", lambda run, bundle: "MLflow argus version 1")  # MLflow back
    assert reg.handler({"run": "argus_m"}, None)["results"][0]["ok"]
    assert aws.keys(aws.models, "handover/") == []


def test_registrar_retry_skips_files_already_copied(aws):
    reg = registrar(aws)
    handover(aws, "argus_r", {"a.bin": b"1", "b.bin": b"2"})
    reg.register("argus_r")
    handover(aws, "argus_r", {"a.bin": b"1", "b.bin": b"2"})
    reg.s3.copies.clear()
    reg.register("argus_r")
    assert reg.s3.copies == ["models/argus_r/bundle.json"]


# ------------------------------------------------------------------ retrain (Hyperstack is not AWS: a stand-in)
class FakeHyperstack:
    vms_now: list = []
    created: list = []

    base = ""

    def __init__(self, key, base):
        assert key == "hs-key"
        FakeHyperstack.base = base

    def vms(self, prefix=""):
        return [v for v in FakeHyperstack.vms_now if v["name"].startswith(prefix)]

    def ensure_environment(self, *a):
        pass

    def ensure_keypair(self, *a):
        pass

    def create_vm(self, name, env, flavor, image, key, user_data=None, labels=None):
        FakeHyperstack.created.append({"name": name, "user_data": user_data, "labels": labels, "flavor": flavor})
        return {"id": 7, "status": "CREATING"}

    def delete_vm(self, vm_id):
        FakeHyperstack.vms_now = [v for v in FakeHyperstack.vms_now if v["id"] != vm_id]
        return True


@pytest.fixture
def retrain(aws, monkeypatch):
    mod = load("retrain")
    monkeypatch.setattr(mod, "Hyperstack", FakeHyperstack)
    FakeHyperstack.vms_now, FakeHyperstack.created = [], []
    return mod


def test_retrain_talks_to_the_real_hyperstack_api_unless_the_rehearsal_says_otherwise(retrain, monkeypatch):
    """HYPERSTACK_API_URL is the local rehearsal's (its stand-in); Terraform never sets it."""
    from hyperstack_api import API
    retrain._api({"HYPERSTACK_API_KEY": "hs-key"})
    assert FakeHyperstack.base == API == "https://infrahub-api.nexgencloud.com/v1"
    monkeypatch.setenv("HYPERSTACK_API_URL", "http://hyperstack:8080/v1")
    retrain._api({"HYPERSTACK_API_KEY": "hs-key"})
    assert FakeHyperstack.base == "http://hyperstack:8080/v1"
    tf = (DEPLOY / "terraform").rglob("*.tf")
    assert not any("HYPERSTACK_API_URL" in f.read_text(encoding="utf-8") for f in tf)


START = {"action": "start", "profile": "prod", "run_name": "argus_202612", "requested_by": "test-requester",
         "approved_by": "test-approver", "reason": "monthly refresh"}


def test_retrain_start_creates_one_vm_with_presigned_code_and_env_never_the_api_key(retrain, aws):
    out = retrain.handler(dict(START), None)
    assert out["ok"] and out["vm_name"] == "argus-train-argus-202612"
    ud = FakeHyperstack.created[0]["user_data"]
    assert "train.sh" in ud and "PROFILE=prod" in ud and "RUN_NAME=argus_202612" in ud
    assert "hs-key" not in ud and "KEY_SECRET" not in ud and "=sec" not in ud   # secrets: presigned URL only
    assert "code/argus-abc.tar.gz" in ud and "X-Amz-Signature" in ud           # presigned by S3 (the emulator)
    env = aws.body(aws.models, "retrain/argus_202612/env").decode()             # read from the training secret
    assert "ARGUS_HANDOVER_KEY_SECRET=sec" in env and "HYPERSTACK_API_KEY" not in env
    assert "run=argus_202612" in FakeHyperstack.created[0]["labels"]


def test_the_vm_downloads_the_dataset_archive_through_a_presigned_url(retrain, aws):
    """The dataset comes from the data bucket (argus_sample_data, uploaded by ops.py deploy): no key on the VM."""
    assert retrain.handler(dict(START), None)["ok"]
    ud = FakeHyperstack.created[0]["user_data"]
    line = next(x for x in ud.splitlines() if "argus-sample-data.tar.gz" in x)
    assert aws.data in line and "X-Amz-Signature" in line and "tar xz -C argus_sample_data" in line
    assert ud.index("argus-sample-data.tar.gz") < ud.index("setup_vm.sh")       # the data is there before setup
    assert "test -f argus_sample_data/data/manifest.json" in ud
    env = aws.body(aws.models, "retrain/argus_202612/env").decode()
    assert sorted(line.split("=")[0] for line in env.splitlines()) == sorted(
        ["HF_TOKEN", "ARGUS_HANDOVER_KEY_ID", "ARGUS_HANDOVER_KEY_SECRET", "ARGUS_MODEL_BUCKET", "AWS_REGION",
         "ARGUS_PROFILE"])                                                      # no data credentials of any kind


def test_no_vm_starts_before_the_dataset_is_in_s3(retrain, aws):
    aws.client("s3").delete_object(Bucket=aws.data, Key="dataset/argus-sample-data.tar.gz")
    out = retrain.handler(dict(START), None)
    assert not out["ok"] and "no dataset" in out["error"] and "ops.py dataset" in out["error"]
    assert not FakeHyperstack.created


def test_the_archive_key_is_one_value_everywhere(monkeypatch):
    """Terraform local.dataset_key (the Lambda and the GPU host) = what argus_sample_data/ingest.py uploads."""
    monkeypatch.syspath_prepend(str(DEPLOY.parent / "argus_sample_data"))
    import ingest
    assert f'dataset_key = "{ingest.ARCHIVE_KEY}"' in module("storage")
    root = (DEPLOY / "terraform" / "main.tf").read_text(encoding="utf-8")
    assert root.count("dataset_key") >= 2 and re.search(r"dataset_key\s+= module\.storage\.dataset_key", root)
    assert "DATASET_KEY        = var.dataset_key" in module("functions")
    assert "dataset_key = var.dataset_key" in module("gpu_host")


@pytest.mark.parametrize("change,error", [({"profile": "base"}, "profile"), ({"run_name": "Bad"}, "run_name"),
                                          ({"run_name": ""}, "run_name")])
def test_retrain_start_refuses_bad_requests(retrain, change, error):
    out = retrain.handler({**START, **change}, None)
    assert not out["ok"] and error in out["error"] and not FakeHyperstack.created


def test_retrain_runs_one_vm_at_a_time_and_never_retrains_a_registered_run(retrain, aws):
    FakeHyperstack.vms_now = [{"id": 1, "name": "argus-train-argus-202611", "status": "ACTIVE"}]
    assert "one at a time" in retrain.handler(dict(START), None)["error"]
    FakeHyperstack.vms_now = []
    aws.put(aws.models, "models/argus_202612/bundle.json", b"{}")
    assert "already registered" in retrain.handler(dict(START), None)["error"]


def test_scheduled_run_names_get_the_month(retrain):
    out = retrain.handler({**START, "run_name": "argus_{yyyymm}"}, None)
    assert out["ok"] and out["vm_name"].startswith("argus-train-argus-2")


def test_reaper_deletes_finished_and_overrun_vms_only(retrain, aws):
    an_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    FakeHyperstack.vms_now = [
        {"id": 1, "name": "argus-train-argus-a", "status": "ACTIVE", "created_at": an_hour_ago},
        {"id": 2, "name": "argus-train-argus-b", "status": "ACTIVE", "created_at": "2000-01-01T00:00:00"},
        {"id": 3, "name": "argus-train-argus-c", "status": "ACTIVE", "created_at": "2099-01-01T00:00:00"},
    ]
    aws.put(aws.models, "handover/argus_a/bundle.json", b"{}")       # no labels: the run comes back from the VM name
    out = retrain.handler({"action": "reap"}, None)
    assert sorted(d["name"] for d in out["deleted"]) == ["argus-train-argus-a", "argus-train-argus-b"]
    assert [v["id"] for v in FakeHyperstack.vms_now] == [3]


def test_a_prod_retrain_starts_without_hf_token(retrain, aws):
    """The production pilots are ungated (Qwen 2.5, Mistral): HF_TOKEN is optional, also for the retrain Lambda."""
    sm = aws.client("secretsmanager")
    sec = json.loads(sm.get_secret_value(SecretId=os.environ["TRAINING_SECRET"])["SecretString"])
    sec.pop("HF_TOKEN")
    sm.put_secret_value(SecretId=os.environ["TRAINING_SECRET"], SecretString=json.dumps(sec))
    out = retrain.handler(dict(START), None)
    assert out["ok"], out
    assert "HF_TOKEN" not in aws.body(aws.models, "retrain/argus_202612/env").decode()


def test_a_setup_error_on_the_vm_is_reported_as_failed_by_its_user_data(retrain):
    retrain.handler(dict(START), None)
    ud = FakeHyperstack.created[0]["user_data"]
    trap = next(line for line in ud.splitlines() if line.startswith("trap "))
    assert trap.endswith("ERR") and "sudo -u ubuntu bash deploy/hyperstack/report_failure.sh argus_202612 $c" in trap
    assert ud.index("trap ") < ud.index("setup_vm.sh")


def test_the_user_data_never_traces_its_commands_so_no_presigned_url_reaches_the_console_log(retrain):
    """Bug: `set -eux` printed every command, presigned URLs included (the .env with the hand-over key), to the
    Hyperstack serial console, which anyone with the project's console access can read."""
    retrain.handler(dict(START), None)
    ud = FakeHyperstack.created[0]["user_data"]
    assert "X-Amz-Signature" in ud                                              # the URLs are there...
    sets = [line for line in ud.splitlines() if line.startswith("set -")]
    assert sets and not any("x" in s.split()[1] for s in sets), sets            # ...and never echoed
    assert "set -o xtrace" not in ud and "bash -x" not in ud


def test_setup_and_training_start_only_after_cloud_init_has_finished(retrain):
    """Bug (console run argus_smoke_live): train.sh started its container inside cloud-init; the image's next boot step
    (disabling nvidia-fabricmanager) reloaded systemd, and the running container lost the GPU ("No CUDA GPUs are
    available"). Setup and training now run in a systemd unit of their own that first waits for cloud-init."""
    retrain.handler(dict(START), None)
    ud = FakeHyperstack.created[0]["user_data"]
    inner = ud[ud.index("<<'ARGUS_TRAIN'\n"):ud.index("\nARGUS_TRAIN\n")]       # quoted heredoc: written, not run
    assert inner.index("cloud-init status --wait") < inner.index("setup_vm.sh") < inner.index("train.sh")
    assert "trap '" in inner and "report_failure.sh argus_202612 $c" in inner   # a setup error still reports FAILED
    outer = ud.replace(inner, "")
    commands = "\n".join(line for line in outer.splitlines() if not line.startswith("#")).replace(".argus_train.sh", "")
    assert "setup_vm.sh" not in commands and "train.sh" not in commands      # nothing starts inside cloud-init
    launch = next(line.strip() for line in outer.splitlines() if line.strip().startswith("systemd-run "))
    assert "--unit=argus-train" in launch and "KillMode=process" in launch and launch.endswith(".argus_train.sh")
    assert outer.index("cat > .argus_train.sh") < outer.index("chown -R ubuntu") < outer.index("systemd-run ")
    # no systemd (the rehearsal's VM stand-in container): the same script runs in place, its exit code kept
    assert "if [ -d /run/systemd/system ]" in outer and "  bash /home/ubuntu/argus/.argus_train.sh || exit $?" in outer
    assert "while sudo -u ubuntu tmux has-session -t train" in inner            # the unit lives as long as training


def test_the_console_shows_the_profile_when_the_vm_list_returns_no_labels(retrain):
    """Bug: the VM list came back without the labels the VM was created with, and the console's Training VMs table
    showed no profile. The start keeps them in retrain/<run>/meta.json too."""
    assert retrain.handler({**START, "profile": "smoke", "flavor": "n3-A100x2"}, None)["ok"]
    FakeHyperstack.vms_now = [{"id": 7, "name": "argus-train-argus-202612", "status": "ACTIVE", "created_at": _ago(1)}]
    vm = retrain.handler({"action": "status"}, None)["vms"][0]
    assert (vm["run_name"], vm["profile"], vm["flavor"], vm["resume"]) == ("argus_202612", "smoke", "n3-A100x2", False)


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")


def test_reaper_deletes_a_vm_that_reported_a_failure_and_mails_its_log_lines(retrain, aws):
    FakeHyperstack.vms_now = [{"id": 4, "name": "argus-train-argus-d", "status": "ACTIVE", "created_at": _ago(2)},
                              {"id": 5, "name": "argus-train-argus-e", "status": "ACTIVE", "created_at": _ago(2)}]
    aws.put(aws.models, "handover/argus_d/FAILED", b"run: argus_d\nexit code: 3\n----\nCUDA out of memory\n")
    out = retrain.handler({"action": "reap"}, None)
    assert out["deleted"] == [{"name": "argus-train-argus-d", "why": "training failed (exit code 3)"}]
    assert [v["id"] for v in FakeHyperstack.vms_now] == [5]                    # the healthy run keeps training
    mail = aws.messages(aws.queue)[-1]
    assert "argus-train-argus-d" in mail["Subject"] and "CUDA out of memory" in mail["Message"]
    assert "handover/argus_d/FAILED" in aws.keys(aws.models, "handover/")       # the record stays


def test_reaper_ignores_a_bundle_older_than_the_vm(retrain, aws):
    """Bug: the reaper took ANY bundle.json of the run's name as "landed", so retraining a name whose earlier hand-over
    was rejected (kept 14 days) got the fresh VM deleted at the next pass (<= 30 min) and the run was lost."""
    aws.put(aws.models, "handover/argus_g/bundle.json", b"{}")                       # an earlier, rejected hand-over
    FakeHyperstack.vms_now = [{"id": 7, "name": "argus-train-argus-g", "status": "ACTIVE",
                               "created_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")}]
    assert retrain.handler({"action": "reap"}, None)["deleted"] == []
    assert [v["id"] for v in FakeHyperstack.vms_now] == [7]


def test_reaper_ignores_a_failure_report_older_than_the_vm(retrain, aws):
    """A FAILED left by an earlier run of the same name must not delete the new VM."""
    aws.put(aws.models, "handover/argus_f/FAILED", b"run: argus_f\nexit code: 1\n")
    FakeHyperstack.vms_now = [{"id": 6, "name": "argus-train-argus-f", "status": "ACTIVE",
                               "created_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")}]
    assert retrain.handler({"action": "reap"}, None)["deleted"] == []
    assert [v["id"] for v in FakeHyperstack.vms_now] == [6]


def test_the_reaper_never_touches_a_vm_an_operator_machine_drives(retrain, aws):
    """hs.py names its VMs argus-laptop-<run> and deletes them itself (after its download). Before, they were
    argus-train-* too, and the reaper deleted them once bundle.json landed (mid-download), with --keep-vm, or at 30 h."""
    FakeHyperstack.vms_now = [{"id": 8, "name": "argus-laptop-argus-g", "status": "ACTIVE", "created_at": "2000-01-01T00:00:00"}]
    aws.put(aws.models, "handover/argus_g/bundle.json", b"{}")
    assert retrain.handler({"action": "reap"}, None)["deleted"] == []
    assert [v["id"] for v in FakeHyperstack.vms_now] == [8]
    assert retrain.handler({"action": "status"}, None)["vms"] == []            # the console lists its own VMs only
    assert "one at a time" in retrain.handler(dict(START), None)["error"]      # but it still counts as a running VM


def test_stop_and_the_reaper_delete_every_version_of_the_vm_env_copy(retrain, aws):
    """retrain/<run>/env holds the VM's upload key. `stop` left it behind, and in the versioned bucket a plain delete
    only hides it."""
    aws.client("s3").put_bucket_versioning(Bucket=aws.models, VersioningConfiguration={"Status": "Enabled"})
    assert retrain.handler(dict(START), None)["ok"]
    aws.put(aws.models, "retrain/argus_202612/env", b"ARGUS_HANDOVER_KEY_SECRET=second-version\n")
    FakeHyperstack.vms_now = [{"id": 7, "name": "argus-train-argus-202612", "status": "ACTIVE", "created_at": _ago(1)}]
    assert retrain.handler({"action": "stop", "vm_id": 7, "requested_by": "test-requester"}, None)["ok"]
    listed = aws.client("s3").list_object_versions(Bucket=aws.models, Prefix="retrain/")
    assert listed.get("Versions", []) == [] and listed.get("DeleteMarkers", []) == []


def test_s3_reads_never_cover_the_whole_models_bucket_and_retrain_env_expires():
    ecs = module("services")
    block = ecs[ecs.index("  models_read = ["):ecs.index("  task_policies = {")]
    assert 'arn}/*"' not in block and '["models", "code"]' in block
    stream = ecs[ecs.index("    stream = ["):ecs.index("    console = concat(")]
    assert 'data_bucket.arn}/holdout/*"' in stream and 'data_bucket.arn}/*"' not in stream   # the replay data, not the dataset
    storage = module("storage")
    rule = storage[storage.index('id     = "retrain-env"'):]
    assert 'prefix = "retrain/"' in rule[:300] and "expiration { days = 1 }" in rule[:300]


def test_the_registrar_is_triggered_by_bundle_json_only_never_by_failed():
    tf = module("functions")
    block = tf[tf.index('resource "aws_s3_bucket_notification"'):]
    assert 'filter_prefix       = "handover/"' in block and 'filter_suffix       = "/bundle.json"' in block


# ---- start options (items: overrides from the UI, machine size, resume a failed run), the same on every console
def test_start_passes_overrides_quoted_and_the_chosen_flavor(retrain):
    out = retrain.handler({**START, "overrides": ["train.lr=1e-4", " cpt.max_steps=5 ", "note=a b;rm -rf /"],
                           "flavor": "n3-A100x2"}, None)
    assert out["ok"] and out["flavor"] == "n3-A100x2", out
    vm = FakeHyperstack.created[0]
    line = next(x for x in vm["user_data"].splitlines() if "train.sh" in x and "RUN_NAME" in x)
    assert line.endswith("train.sh --set=train.lr=1e-4 --set=cpt.max_steps=5 '--set=note=a b;rm -rf /'")
    assert vm["flavor"] == "n3-A100x2" and "flavor=n3-A100x2" in vm["labels"]


def test_start_uses_the_default_flavor_and_no_overrides(retrain):
    assert retrain.handler(dict(START), None)["ok"]
    vm = FakeHyperstack.created[0]
    assert vm["flavor"] == "n3-A100x1" and "--set" not in vm["user_data"] and "RESUME" not in vm["user_data"]


@pytest.mark.parametrize("change,error", [
    ({"flavor": "n3-H100x8"}, "flavor"), ({"overrides": ["no-equals"]}, "overrides"),
    ({"overrides": ["a=1\nb=2"]}, "overrides"), ({"overrides": "a=1"}, "overrides"),
    ({"overrides": [f"k{i}=1" for i in range(41)]}, "overrides"), ({"profile": "base"}, "profile"),
    ({"profile": "prod_a100"}, "profile"), ({"profile": "../x"}, "profile")])
def test_start_refuses_bad_options_before_any_vm(retrain, change, error):
    out = retrain.handler({**START, **change}, None)
    assert not out["ok"] and error in out["error"] and not FakeHyperstack.created


def test_a_custom_profile_must_be_in_the_deployed_code(retrain, aws):
    out = retrain.handler({**START, "profile": "fast"}, None)
    assert not out["ok"] and "not in the deployed code" in out["error"] and not FakeHyperstack.created
    aws.put(aws.models, "code/configs/fast.yaml", b"inherits: base\n")
    aws.put(aws.models, "code/configs/base.yaml", b"{}")
    aws.put(aws.models, "code/configs/prod.yaml", b"{}")
    assert retrain.handler({**START, "profile": "fast"}, None)["ok"]
    assert "PROFILE=fast" in FakeHyperstack.created[0]["user_data"]
    FakeHyperstack.vms_now = []
    st = retrain.handler({"action": "status"}, None)
    assert st["profiles"] == ["prod", "smoke", "fast"]
    assert st["flavors"] == ["n3-A100x1", "n3-A100x2"] and st["flavor"] == "n3-A100x1"


def test_resume_needs_the_partial_run_and_unpacks_it_before_training(retrain, aws):
    out = retrain.handler({**START, "resume": True}, None)
    assert not out["ok"] and "nothing to resume" in out["error"] and not FakeHyperstack.created
    aws.put(aws.models, "handover/argus_202612/partial.tar", b"tar")
    assert retrain.handler({**START, "resume": True}, None)["ok"]
    ud = FakeHyperstack.created[0]["user_data"]
    assert "handover/argus_202612/partial.tar" in ud and "tar xf - -C training/outputs" in ud
    assert ud.index("partial.tar") < ud.index("setup_vm.sh") and "FORCE=1 RESUME=1 bash deploy/hyperstack/train.sh" in ud
    assert "resume=1" in FakeHyperstack.created[0]["labels"]
    FakeHyperstack.vms_now = []
    assert [r["run"] for r in retrain.handler({"action": "status"}, None)["resumable"]] == ["argus_202612"]


def test_a_registered_run_is_never_resumed(retrain, aws):
    aws.put(aws.models, "handover/argus_202612/partial.tar", b"tar")
    aws.put(aws.models, "models/argus_202612/bundle.json", b"{}")
    assert "already registered" in retrain.handler({**START, "resume": True}, None)["error"]


# ---- VMs started from an operator's machine (argus-laptop-*): cleaned up once that machine evidently left them
def _laptop(vm_id, run, created, labels=()):
    return {"id": vm_id, "name": f"argus-laptop-{run.replace('_', '-')}", "status": "ACTIVE", "created_at": created,
            "labels": [{"label": f"run={run}"}, *({"label": x} for x in labels)]}


def test_the_reaper_deletes_a_laptop_vm_whose_run_landed_after_the_grace(retrain, aws, monkeypatch):
    monkeypatch.setattr(retrain, "LAPTOP_GRACE_HOURS", 0)
    FakeHyperstack.vms_now = [_laptop(11, "argus_l1", _ago(3)), _laptop(12, "argus_l2", _ago(3)),
                              _laptop(13, "argus_l3", _ago(3), ["keep=1"])]
    aws.put(aws.models, "handover/argus_l1/bundle.json", b"{}")
    aws.put(aws.models, "handover/argus_l2/FAILED", b"run: argus_l2\nexit code: 2\n")
    aws.put(aws.models, "handover/argus_l3/bundle.json", b"{}")
    out = retrain.handler({"action": "reap"}, None)
    assert sorted(d["name"] for d in out["deleted"]) == ["argus-laptop-argus-l1", "argus-laptop-argus-l2"]
    assert "partial.tar" in next(d["why"] for d in out["deleted"] if d["name"].endswith("l2"))
    assert [v["id"] for v in FakeHyperstack.vms_now] == [13]                    # kept on purpose (--keep-vm)


def test_the_reaper_gives_the_laptop_time_and_never_deletes_an_unsaved_run(retrain, aws):
    FakeHyperstack.vms_now = [_laptop(14, "argus_l4", _ago(3)), _laptop(15, "argus_l5", _ago(30.2)),
                              _laptop(16, "argus_l6", (datetime.now(timezone.utc) + timedelta(minutes=5))
                                      .strftime("%Y-%m-%dT%H:%M:%S"))]
    aws.put(aws.models, "handover/argus_l4/bundle.json", b"{}")      # just landed: the laptop is downloading it
    aws.put(aws.models, "handover/argus_l6/bundle.json", b"{}")      # older than the VM: an earlier run's
    assert retrain.handler({"action": "reap"}, None)["deleted"] == []
    assert sorted(v["id"] for v in FakeHyperstack.vms_now) == [14, 15, 16]
    mail = aws.messages(aws.queue)[-1]                                # past the time limit, saved nowhere: e-mail
    assert "still running" in mail["Subject"] and "argus-laptop-argus-l5" in mail["Subject"]


def test_unknown_action(retrain):
    assert not retrain.handler({"action": "rm"}, None)["ok"]


# ------------------------------------------------------------------ weekly report (MLOPS-03)
@pytest.fixture
def report_env(aws, monkeypatch):
    ns, prefix = "Argus/" + aws.name("test"), aws.name("argus-test") + "-"
    param = "/" + aws.name("argus") + "/active-run"
    ssm, cw = aws.client("ssm"), aws.client("cloudwatch")
    ssm.put_parameter(Name=param, Value="argus_prod", Type="String")
    aws.on_cleanup(lambda: ssm.delete_parameter(Name=param))
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    stream = [{"Name": "Service", "Value": "stream"}]
    cw.put_metric_data(Namespace=ns, MetricData=[
        {"MetricName": n, "Dimensions": stream, "Timestamp": yesterday, "Value": v, "Unit": "Count"}
        for n, v in (("Transactions", 200), ("Allowed", 180), ("Reviewed", 12), ("Blocked", 8), ("FailOpen", 1),
                     ("AuthErrors", 0), ("LabelledFraud", 10), ("FraudMissed", 2))])
    alarm = prefix + "kinesis-lag"
    cw.put_metric_alarm(AlarmName=alarm, Namespace=ns, MetricName="StreamLagMs", Dimensions=stream, Statistic="Maximum",
                        Period=60, EvaluationPeriods=1, Threshold=60000, ComparisonOperator="GreaterThanThreshold")
    cw.set_alarm_state(AlarmName=alarm, StateValue="ALARM", StateReason="test")
    aws.on_cleanup(lambda: cw.delete_alarms(AlarmNames=[alarm]))
    env = {"CW_NAMESPACE": ns, "ACTIVE_RUN_PARAM": param, "ALARM_PREFIX": prefix}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return {**env, "alarm": alarm, "day": yesterday.date().isoformat()}


def test_weekly_report_reads_cloudwatch_and_writes_s3_and_the_email(aws, report_env):
    mod = load("weekly_report")
    out = mod.handler({}, None)
    day = out["key"].rsplit("/", 1)[1][:-3]
    assert out["ok"] and sorted(aws.keys(aws.models, "reports/weekly/")) == [f"reports/weekly/{day}.json",
                                                                             f"reports/weekly/{day}.md"]
    r = json.loads(aws.body(aws.models, f"reports/weekly/{day}.json"))
    assert r["serving_run"] == "argus_prod" and r["total"]["Transactions"] == 200 and r["total"]["Blocked"] == 8
    assert r["block_rate"] == 0.04 and r["fraud_missed_rate"] == 0.2
    assert [d["day"] for d in r["daily"]] == [report_env["day"]] and r["alarms_firing"] == [report_env["alarm"]]
    mail = aws.messages(aws.queue)[-1]
    assert mail["Subject"] == f"ARGUS weekly report {day}" and "| transactions | 200 |" in mail["Message"]


# ------------------------------------------------------------------ deployed and invoked on Floci's Lambda service
def test_the_weekly_report_runs_as_a_lambda_function(aws, report_env):
    """The function packaged as Terraform packages it (one file, handler <module>.handler, python3.13), created and
    invoked on the emulator: it runs in the AWS Lambda runtime image and reaches S3 / CloudWatch / SSM / SNS."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.write(LAMBDA / "weekly_report.py", "weekly_report.py")
    lam, name = aws.client("lambda"), aws.name("argus-test-weekly")
    env = {"CW_NAMESPACE": report_env["CW_NAMESPACE"], "MODEL_BUCKET": aws.models, "ALERTS_TOPIC": "",
           "ACTIVE_RUN_PARAM": report_env["ACTIVE_RUN_PARAM"], "ALARM_PREFIX": report_env["ALARM_PREFIX"]}
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="weekly_report.handler", Timeout=120,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": buf.getvalue()},
                        Environment={"Variables": env})
    aws.on_cleanup(lambda: lam.delete_function(FunctionName=name))
    lam.get_waiter("function_active_v2").wait(FunctionName=name)
    import boto3
    from botocore.config import Config
    slow = boto3.client("lambda", region_name="ap-south-1", endpoint_url=aws.url,       # a cold start pulls the image
                        config=Config(read_timeout=300, retries={"max_attempts": 0}))
    resp = slow.invoke(FunctionName=name, Payload=b"{}")
    payload = json.loads(resp["Payload"].read())
    assert "FunctionError" not in resp, payload
    assert payload["ok"] and payload["key"] in aws.keys(aws.models, "reports/weekly/")
    assert json.loads(aws.body(aws.models, payload["key"][:-3] + ".json"))["total"]["Transactions"] == 200
