"""deploy/ops.py: Terraform settings carried to CI, the allow-list, what may serve live traffic (run status, the
Fraud Model API's health), .env handling, the command line, and its AWS commands (dataset, code, secrets, serve,
status, users, Lambda invocations, emptying buckets for `down`) with the real AWS CLI against Floci."""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ops  # noqa: E402


@pytest.fixture
def clean_env(monkeypatch):
    for k in [k for k in os.environ if k.startswith("TF_VAR_") or k in ("TF_VARS", "GITHUB_ACTIONS")]:
        monkeypatch.delenv(k)
    return monkeypatch


def test_ci_gets_every_terraform_setting_of_this_machine(clean_env):
    for k, v in {"TF_VAR_certificate_arn": "arn:acm:x", "TF_VAR_region": "ap-south-1", "TF_VAR_events_per_sec": "5",
                 "TF_VAR_allowed_cidrs": '["203.0.113.7/32"]', "TF_VAR_gpu_host_enabled": "false"}.items():
        clean_env.setenv(k, v)
    saved = ops.saved_tf_vars()
    # region: from AWS_REGION; allowed_cidrs: its own repository variable (ALLOWED_CIDRS)
    assert saved == {"certificate_arn": "arn:acm:x", "events_per_sec": "5", "gpu_host_enabled": "false"}
    for k in list(saved):
        clean_env.delenv(f"TF_VAR_{k}")
    clean_env.setenv("TF_VARS", json.dumps(saved))
    clean_env.setenv("TF_VAR_events_per_sec", "9")  # an explicit value in CI still wins
    ops.restore_tf_vars()
    assert os.environ["TF_VAR_certificate_arn"] == "arn:acm:x" and os.environ["TF_VAR_events_per_sec"] == "9"


def test_saved_tf_vars_are_compared_lower_case(clean_env):
    """Windows reports environment variables upper-case."""
    clean_env.setenv("TF_VAR_ALERT_EMAIL", "ops@example.com")
    clean_env.setenv("TF_VAR_REGION", "eu-west-1")
    assert ops.saved_tf_vars() == {"alert_email": "ops@example.com"}


def test_allow_list(clean_env):
    clean_env.setenv("TF_VAR_allowed_cidrs", '["203.0.113.7/32"]')
    assert ops.allowed_cidrs() == ["203.0.113.7/32"]
    clean_env.delenv("TF_VAR_allowed_cidrs")
    clean_env.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(SystemExit):  # CI must never invent an allow-list (it would be the runner's own IP)
        ops.allowed_cidrs()


def test_an_empty_workflow_variable_does_not_hide_the_saved_value(clean_env):
    clean_env.setenv("TF_VARS", json.dumps({"certificate_arn": "arn:acm:x"}))
    clean_env.setenv("TF_VAR_certificate_arn", "")  # `TF_VAR_certificate_arn: ${{ vars.CERT }}` with CERT unset
    ops.restore_tf_vars()
    assert os.environ["TF_VAR_certificate_arn"] == "arn:acm:x"
    clean_env.setenv("TF_VAR_alert_email", "")
    assert "alert_email" not in ops.saved_tf_vars()  # an empty value is never carried to CI


# ------------------------------------------------------------------ what may serve live traffic (no override)
@pytest.mark.parametrize("status,refused", [("candidate", False), ("unverified", True), ("test", True),
                                            ("rejected", True), (None, True), ("", True), ("mystery", True)])
def test_run_refusal(status, refused):
    why = ops.run_refusal(status, "argus_x")
    assert (why is not None) == refused
    if status == "test":
        assert "test run" in why


HEALTHY = {"status": "ok", "scorer": "ok", "model_version": "argus-xgb-x", "active_run": "argus_prod",
           "active_run_status": "candidate", "setup": "production"}


def test_test_setup_serving_refuses_the_test_setup_and_test_runs():
    assert ops.test_setup_serving(HEALTHY) is None
    assert "test setup" in ops.test_setup_serving({**HEALTHY, "setup": "test"})
    assert "test run" in ops.test_setup_serving({**HEALTHY, "active_run_status": "test", "active_run": "smoke"})
    older = {k: v for k, v in HEALTHY.items() if k != "setup"}
    assert "older version" in ops.test_setup_serving(older)


def test_describe_health():
    ok, msg = ops.describe_health(HEALTHY)
    assert ok and "argus-xgb-x" in msg and "production setup" in msg
    ok, msg = ops.describe_health({**HEALTHY, "setup": "test"})
    assert not ok and msg.startswith("refused: ")
    ok, msg = ops.describe_health({**HEALTHY, "scorer": "down", "status": "down"})
    assert not ok and "no active model" in msg and not msg.startswith("refused")


# ------------------------------------------------------------------ .env, code tarball, command line
def test_env_file_last_value_wins_and_survives_a_powershell_append(clean_env, tmp_path):
    clean_env.delenv("ARGUS_X", raising=False)
    clean_env.delenv("ARGUS_Y", raising=False)
    env = tmp_path / ".env"
    env.write_bytes(b"ARGUS_X=old\nARGUS_Y=keep\n" + "ARGUS_X=new\n".encode("utf-16"))  # Windows PowerShell >>
    ops.load_env(env)
    assert os.environ["ARGUS_X"] == "new" and os.environ["ARGUS_Y"] == "keep"
    clean_env.setenv("ARGUS_X", "from-shell")
    ops.load_env(env)
    assert os.environ["ARGUS_X"] == "from-shell"  # the real environment still wins
    clean_env.delenv("ARGUS_X")
    clean_env.delenv("ARGUS_Y")


def test_env_set_replaces_keys_and_keeps_the_rest(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nARGUS_HANDOVER_KEY_ID=old\nB=2\n", encoding="utf-8")
    ops.env_set(env, {"ARGUS_HANDOVER_KEY_ID": "new", "AWS_REGION": "ap-south-1"})
    lines = env.read_text(encoding="utf-8").splitlines()
    assert lines == ["A=1", "B=2", "ARGUS_HANDOVER_KEY_ID=new", "AWS_REGION=ap-south-1"]


def test_the_code_tarball_has_what_the_gpu_host_and_training_vm_build_from():
    sys.path.insert(0, str(ops.ROOT / "deploy" / "hyperstack"))
    from bundle import code_tar
    with tarfile.open(fileobj=io.BytesIO(code_tar(ops.ROOT, ops.CODE)), mode="r:gz") as tar:
        names = tar.getnames()
        sh = tar.extractfile("deploy/hyperstack/train.sh").read()
        mode = tar.getmember("deploy/hyperstack/train.sh").mode
    for must in ("docker-compose.yml", "training/Dockerfile", "training/requirements.txt", "scoring_api/Dockerfile",
                 "deploy/common.sh", "deploy/hyperstack/setup_vm.sh", "deploy/hyperstack/upload.sh"):
        assert must in names, must
    assert not [n for n in names if n.startswith(("training/data/", "training/outputs/", "training/.hf_cache/"))
                or n.endswith("/.env") or n == ".env" or "__pycache__" in n]
    assert b"\r\n" not in sh and mode == 0o755


def test_images_on_ecr_are_the_small_ones_and_every_build_context_exists():
    assert set(ops.IMAGES) == {"stream", "platform", "frontend", "mlflow"}   # scoring + training: built on the GPU host
    for name, ctx in ops.IMAGES.items():
        assert (ctx / "Dockerfile").exists(), name
    root = (ops.INFRA / "main.tf").read_text(encoding="utf-8")
    assert 'repositories = ["stream", "platform", "frontend", "mlflow"]' in root   # module.registry


def test_command_line_parses_every_command(monkeypatch, tmp_path):
    seen = {}
    for name in ("check", "status", "audit", "secrets", "serve", "register", "retrain", "user", "down", "images"):
        monkeypatch.setattr(ops, {"check": "check", "status": "status", "audit": "audit", "secrets": "secrets",
                                  "serve": "serve", "register": "register", "retrain": "retrain", "user": "user",
                                  "down": "down", "images": "build_push"}[name],
                            lambda *a, _n=name, **k: seen.setdefault(_n, a) or True)
    monkeypatch.setattr(ops, "preflight", lambda *a, **k: None)
    monkeypatch.setattr(ops, "git_tag", lambda: "t1")
    for argv in (["status"], ["audit"], ["secrets"], ["serve", "argus_prod"], ["register", "argus_x"],
                 ["retrain", "start", "--profile", "smoke", "--run", "argus_s1"], ["user", "add", "a@b.c", "mlops"],
                 ["down", "--all", "-y"], ["images", "stream", "mlflow"]):
        ops.main(argv)
    assert seen["serve"][1] == "argus_prod"
    assert seen["retrain"][1:] == ("start", "smoke", "argus_s1", "", "", [], False)        # no size, overrides, resume
    seen.pop("retrain")
    monkeypatch.setattr(ops, "ROOT", tmp_path)
    (tmp_path / "training" / "configs").mkdir(parents=True)
    for name in ("fast", "base", "prod"):
        (tmp_path / "training" / "configs" / f"{name}.yaml").write_text("extends: base.yaml\n", encoding="utf-8")
    ops.main(["retrain", "start", "--profile", "fast", "--run", "argus_s2", "--flavor", "n3-A100x2", "--set", "a.b=1",
              "--set", "c.d=2", "--resume"])
    assert seen["retrain"][1:] == ("start", "fast", "argus_s2", "", "n3-A100x2", ["a.b=1", "c.d=2"], True)
    assert seen["user"][1:] == ("add", "a@b.c", ["mlops"])
    assert seen["down"][1:] == (True, True)
    assert seen["images"][1:] == ("t1", ("stream", "mlflow"))
    with pytest.raises(SystemExit):
        ops.main(["images", "scoring"])        # never pushed from a laptop
    for bad in ("demo", "base", "prod_a100", "../fast"):
        with pytest.raises(SystemExit):
            ops.main(["retrain", "start", "--profile", bad])


def test_serve_refuses_a_bad_run_name_before_touching_aws(monkeypatch):
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: pytest.fail("AWS was called"))
    with pytest.raises(SystemExit, match="lower-case"):
        ops.serve(None, "Bad Name")


def test_a_machine_without_git_still_gets_an_image_tag_and_no_repository(monkeypatch):
    """A code export or a minimal container has no git: ops.py falls back instead of crashing."""
    def no_git(cmd, *a, **k):
        if cmd[0] == "git":
            raise FileNotFoundError("git")
        raise AssertionError(cmd)
    monkeypatch.setattr(ops.subprocess, "run", no_git)
    assert ops.git_tag().startswith("build-")
    assert ops.detect_repo() == ""


# ------------------------------------------------------------------ the AWS commands, against Floci (fixture floci)
@pytest.fixture
def ctx(floci, monkeypatch, tmp_path):
    """ops.py's context on the emulator: a unique project (its own bucket names), the real AWS CLI. Only the
    non-AWS parts are replaced: Terraform's outputs (passed in), the tools check and HOME (no SSH key)."""
    import argparse
    monkeypatch.setattr(ops, "preflight", lambda need_docker=True: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HYPERSTACK_SSH_KEY", raising=False)
    c = ops.Ctx(argparse.Namespace(region="ap-south-1", project=floci.name("argust"), environment="prod",
                                   github_repo="org/repo"))
    assert c.account == "000000000000"                                   # sts get-caller-identity, on the emulator
    floci.ctx = c
    return c


def bucket_of(floci, c, kind):
    s3 = floci.client("s3")
    s3.create_bucket(Bucket=c.bucket(kind), CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    floci._buckets.append(c.bucket(kind))
    return c.bucket(kind)


def test_image_exists_asks_the_registry(floci, ctx):
    ecr = floci.client("ecr")
    ecr.create_repository(repositoryName=f"{ctx.name}/stream")
    floci.on_cleanup(lambda: ecr.delete_repository(repositoryName=f"{ctx.name}/stream", force=True))
    assert not ops.image_exists(ctx, "stream", "t-not-pushed")
    assert not ops.image_exists(ctx, "frontend", "t1")                     # no such repository


def test_down_refuses_a_protected_environment_before_destroying_anything(floci, ctx, monkeypatch):
    s3 = floci.client("s3")
    s3.create_bucket(Bucket=ctx.state_bucket, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    floci._buckets.append(ctx.state_bucket)
    monkeypatch.setattr(ops, "tf_init", lambda c: None)
    monkeypatch.setattr(ops, "tf_outputs", lambda: {"protect_data": True})
    monkeypatch.setattr(ops, "empty_bucket", lambda b: pytest.fail("the audit bucket was emptied"))
    with pytest.raises(SystemExit, match="protect_data"):
        ops.down(ctx, yes=True)


def test_down_empties_a_versioned_bucket_every_version_and_delete_marker(floci, ctx):
    bucket = floci.bucket("argus-audit", versioned=True)
    s3 = floci.client("s3")
    for body in (b"1", b"2"):
        s3.put_object(Bucket=bucket, Key="decisions/a.json", Body=body)
    s3.put_object(Bucket=bucket, Key="decisions/b.json", Body=b"x")
    s3.delete_object(Bucket=bucket, Key="decisions/b.json")               # a delete marker
    assert len(s3.list_object_versions(Bucket=bucket)["Versions"]) == 3
    ops.empty_bucket(bucket)
    left = s3.list_object_versions(Bucket=bucket)
    assert not left.get("Versions") and not left.get("DeleteMarkers")
    ops.empty_bucket(floci.name("argus-gone"))                              # a bucket that is not there: no error


def test_the_code_tarball_lands_in_s3_and_the_code_parameter_points_at_it(floci, ctx, monkeypatch):
    monkeypatch.setattr(ops, "CODE", ("deploy/common.sh",))                # a small tarball: the content is tested above
    models = bucket_of(floci, ctx, "models")
    key = ops.upload_code(ctx, "t1")
    ssm = floci.client("ssm")
    floci.on_cleanup(lambda: ssm.delete_parameter(Name=f"/{ctx.name}/code"))
    root = ops.ROOT / "training" / "configs"   # profiles and gpu/<N>gb.yaml (the VM sizes its batches from them)
    configs = sorted(f"code/configs/{f.relative_to(root).as_posix()}" for f in root.rglob("*.yaml"))
    assert "code/configs/gpu/48gb.yaml" in configs
    assert "code/configs/prod.yaml" in configs and "code/configs/smoke.yaml" in configs
    assert key == "code/argus-t1.tar.gz" and floci.keys(models, "code/") == sorted([key, *configs])
    floci.put(models, "code/configs/removed.yaml", b"x")                   # a profile deleted from the repository
    ops.upload_code(ctx, "t1")
    assert "code/configs/removed.yaml" not in floci.keys(models, "code/")
    assert ssm.get_parameter(Name=f"/{ctx.name}/code")["Parameter"]["Value"] == key
    names = tarfile.open(fileobj=io.BytesIO(floci.body(models, key))).getnames()
    assert any(n.endswith("deploy/common.sh") for n in names)


def _small_kit(tmp_path):
    """A complete two-table dataset in the argus_sample_data layout (manifest, shards, files, reference documents)."""
    import gzip
    import hashlib
    data = tmp_path / "kit" / "data"
    shards = {"customers": "customer_id,created_at,customer_age,home_city,region,is_synthetic\n"
                           "C1,2020-01-01T00:00:00.000+00:00,40,Pune,west,true\n",
              "transactions": "transaction_id,customer_id,amount_paise,transaction_amount,transaction_time,split\n"
                              "T1,C1,1000,10.00,2025-01-01T00:00:00.000+00:00,holdout\n"}
    tables = []
    for name, body in shards.items():
        rel = f"tables/{name}/all/part-00001.csv.gz"
        (data / rel).parent.mkdir(parents=True)
        (data / rel).write_bytes(gzip.compress(body.encode()))
        tables.append({"path": rel, "rows": 1, "table": name})
    holdout = data / "parquet" / "transactions" / "holdout" / "part-00001.parquet"
    holdout.parent.mkdir(parents=True)
    holdout.write_bytes(b"PAR1")
    files = [{"path": "parquet/transactions/holdout/part-00001.parquet",
              "sha256": hashlib.sha256(b"PAR1").hexdigest()}]
    import ingest
    for name in ingest.TOP_LEVEL:
        if name != "manifest.json":
            (data / name).write_text("{}", encoding="utf-8")
    (data / "manifest.json").write_text(json.dumps({"dataset_id": "t", "version": "9.9.9", "tables": tables,
                                                    "files": files}), encoding="utf-8")
    return data


def test_the_dataset_lands_in_the_data_bucket_checked_and_verified(floci, ctx, monkeypatch, tmp_path):
    import ingest
    data = _small_kit(tmp_path)
    monkeypatch.setattr(ingest, "DATA", data)
    monkeypatch.setattr(ops, "HOLDOUT", data / "parquet" / "transactions" / "holdout")
    data_b = bucket_of(floci, ctx, "data")
    ops.seed_dataset(ctx)
    keys = floci.keys(data_b)
    assert "dataset/9.9.9/data/manifest.json" in keys and "dataset/9.9.9/data/tables/customers/all/part-00001.csv.gz" in keys
    assert ingest.ARCHIVE_KEY in keys and "holdout/part-00001.parquet" in keys
    assert json.loads(floci.body(data_b, ingest.CURRENT_KEY)) == {"dataset_id": "t", "version": "9.9.9",
                                                                  "prefix": "dataset/9.9.9/data/"}
    assert ingest.verify(data_b) == []
    names = tarfile.open(fileobj=io.BytesIO(floci.body(data_b, ingest.ARCHIVE_KEY))).getnames()
    assert "data/manifest.json" in names and "data/tables/transactions/all/part-00001.csv.gz" in names
    # complete in S3: a later deploy leaves it as it is (nothing uploaded, the holdout not replaced)
    floci.client("s3").delete_object(Bucket=data_b, Key=ingest.ARCHIVE_KEY)
    assert ingest.verify(data_b) == [f"s3://{data_b}/{ingest.ARCHIVE_KEY}: missing"]
    ops.seed_dataset(ctx)                                                   # incomplete: uploaded again
    assert ingest.verify(data_b) == []


def test_an_unclean_dataset_is_never_uploaded(floci, ctx, monkeypatch, tmp_path):
    import gzip
    import ingest
    data = _small_kit(tmp_path)
    rel = "tables/transactions/all/part-00001.csv.gz"                       # 1000 paise is not 10.01 rupees
    (data / rel).write_bytes(gzip.compress(b"transaction_id,customer_id,amount_paise,transaction_amount,"
                                           b"transaction_time,split\nT1,C1,1000,10.01,2025-01-01T00:00:00+00:00,x\n"))
    monkeypatch.setattr(ingest, "DATA", data)
    data_b = bucket_of(floci, ctx, "data")
    with pytest.raises(SystemExit, match="money_mismatch"):
        ops.seed_dataset(ctx)
    assert floci.keys(data_b, "dataset/") == []


def test_secrets_writes_the_training_keys_without_printing_values(floci, ctx, monkeypatch, capsys):
    sm = floci.client("secretsmanager")
    arn = sm.create_secret(Name=floci.name("argus-training"), SecretString=json.dumps(
        {"OLD_SETTING": "an earlier version wrote this", "HYPERSTACK_API_KEY": "hs-from-another-machine"}))["ARN"]
    floci.on_cleanup(lambda: sm.delete_secret(SecretId=arn, ForceDeleteWithoutRecovery=True))
    monkeypatch.setattr(ops, "tf_output_raw", lambda name: "handover-s3cret")    # Terraform, not AWS
    for k in ops.TRAINING_KEYS:                                              # only what this test sets
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf-t0ken")
    ops.secrets(ctx, {"training_secret_arn": arn, "handover_key_id": "AKIAHANDOVER"})
    values = json.loads(sm.get_secret_value(SecretId=arn)["SecretString"])
    assert "OLD_SETTING" not in values                                       # nothing reads it any more: dropped
    assert values["HYPERSTACK_API_KEY"] == "hs-from-another-machine"         # a setting this code writes: kept
    assert values["HF_TOKEN"] == "hf-t0ken"
    assert values["ARGUS_HANDOVER_KEY_ID"] == "AKIAHANDOVER" and values["ARGUS_HANDOVER_KEY_SECRET"] == "handover-s3cret"
    out = capsys.readouterr()
    assert "hf-t0ken" not in out.out + out.err and "handover-s3cret" not in out.out + out.err
    assert "missing" not in out.out


def registered(floci, ctx, run, status):
    models = bucket_of(floci, ctx, "models")
    floci.put(models, f"models/{run}/bundle.json", json.dumps({"run": run, "status": status, "files": []}).encode())
    ssm, param = floci.client("ssm"), f"/{ctx.name}/active-run"
    ssm.put_parameter(Name=param, Value="none", Type="String")
    floci.on_cleanup(lambda: ssm.delete_parameter(Name=param))
    return {"model_bucket": models, "active_run_parameter": param}, ssm


def test_serve_sets_the_active_run_only_for_a_registered_candidate(floci, ctx, monkeypatch):
    out, ssm = registered(floci, ctx, "argus_ok", "candidate")
    floci.put(out["model_bucket"], "models/argus_t/bundle.json", json.dumps({"status": "test"}).encode())
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: out)            # Terraform's outputs, not AWS
    active = lambda: ssm.get_parameter(Name=out["active_run_parameter"])["Parameter"]["Value"]  # noqa: E731
    with pytest.raises(SystemExit, match="not registered"):
        ops.serve(ctx, "argus_missing")
    with pytest.raises(SystemExit, match="serve refused"):
        ops.serve(ctx, "argus_t")
    assert active() == "none"
    with pytest.raises(SystemExit, match="no GPU host"):                   # gpu_host_enabled=false: nothing to refresh
        ops.serve(ctx, "argus_ok")
    assert active() == "argus_ok"


def test_status_reads_the_active_run_and_the_alarms_firing(floci, ctx, monkeypatch, capsys):
    out, ssm = registered(floci, ctx, "argus_ok", "candidate")
    ssm.put_parameter(Name=out["active_run_parameter"], Value="argus_ok", Type="String", Overwrite=True)
    cw, alarm = floci.client("cloudwatch"), f"{ctx.name}-kinesis-lag"
    # really firing, as CloudWatch evaluates it: set_alarm_state lasts only until the next evaluation (on AWS too),
    # which put it back to OK before `status` read it; missing data treated as breaching keeps it in ALARM
    cw.put_metric_alarm(AlarmName=alarm, Namespace=f"Argus/{ctx.name}", MetricName="StreamLagMs", Statistic="Maximum",
                        Period=60, EvaluationPeriods=1, Threshold=1, ComparisonOperator="GreaterThanThreshold",
                        TreatMissingData="breaching")
    floci.on_cleanup(lambda: cw.delete_alarms(AlarmNames=[alarm]))
    for _ in range(120):
        if cw.describe_alarms(AlarmNames=[alarm])["MetricAlarms"][0]["StateValue"] == "ALARM":
            break
        time.sleep(1)
    else:
        pytest.fail(f"CloudWatch never evaluated {alarm} into ALARM")
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: {**out, "cluster": ctx.name, "services": [f"{ctx.name}-stream"]})
    ops.status(ctx)
    text = capsys.readouterr().out
    assert "active run: argus_ok" in text and f"alarms firing: {alarm}" in text


def test_console_users_are_invited_into_their_groups(floci, ctx, monkeypatch, capsys):
    idp = floci.client("cognito-idp")
    pool = idp.create_user_pool(PoolName=floci.name("argus-test"))["UserPool"]["Id"]
    floci.on_cleanup(lambda: idp.delete_user_pool(UserPoolId=pool))
    for g in ops.GROUPS:
        idp.create_group(UserPoolId=pool, GroupName=g)
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: {"cognito_user_pool_id": pool})
    with pytest.raises(SystemExit, match="usage"):
        ops.user(ctx, "add", "test-approver@example.com", ["root"])
    ops.user(ctx, "add", "test-approver@example.com", ["approver", "analyst"])
    ops.user(ctx, "add", "test-approver@example.com", ["mlops"])            # again: an existing user, one more group
    groups = idp.admin_list_groups_for_user(UserPoolId=pool, Username="test-approver@example.com")["Groups"]
    assert sorted(g["GroupName"] for g in groups) == ["analyst", "approver", "mlops"]
    capsys.readouterr()
    ops.user(ctx, "list", "", [])
    line = next(x for x in capsys.readouterr().out.splitlines() if "test-approver@example.com" in x)
    assert "analyst" in line and "approver" in line and "mlops" in line


def test_register_and_retrain_invoke_their_lambda_functions(floci, ctx, monkeypatch, capsys):
    """`ops.py register <run>` / `retrain ...` through `aws lambda invoke`, on functions running on the emulator."""
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("echo.py", "def handler(event, _c):\n"
                              "    if event.get('action') == 'start':\n"
                              "        return {'ok': False, 'error': 'one at a time'}\n"
                              "    return {'ok': True, 'got': event}\n")
    lam, name = floci.client("lambda"), floci.name("argus-test-echo")
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="echo.handler", Timeout=60,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": buf.getvalue()})
    floci.on_cleanup(lambda: lam.delete_function(FunctionName=name))
    lam.get_waiter("function_active_v2").wait(FunctionName=name)
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: {"registrar_function": name, "retrain_function": name})
    ops.register(ctx, "argus_r1")
    assert '"run": "argus_r1"' in capsys.readouterr().out
    ops.retrain(ctx, "stop", "prod", "", "42")
    assert '"vm_id": "42"' in capsys.readouterr().out
    with pytest.raises(SystemExit):                                         # {"ok": false} -> exit 1
        ops.retrain(ctx, "start", "prod", "argus_r2", "")


def test_the_dataset_command_uploads_then_loads_the_database_and_keeps_the_report(floci, ctx, monkeypatch, tmp_path,
                                                                                  capsys):
    """`ops.py dataset [--force]`: S3 first (seed_dataset), then the dataset Lambda (a stand-in on the emulator that
    answers like deploy/terraform/modules/functions/src/dataset.py); the report is printed and kept for the UI; a database that does
    not match the dataset stops the command."""
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("dataset.py", "def handler(event, _c):\n"
                                 "    ok = event.get('force') is True\n"
                                 "    return {'ok': ok, 'dataset_id': 't', 'version': '9.9.9', 'sent': event,\n"
                                 "            'tables': [{'table': 'customers', 'expected': 1, 'rows': 1 if ok else 0}],\n"
                                 "            'checks': [{'check_name': 'money_mismatch', 'violations': 0}],\n"
                                 "            'balance': [], 'runs': [], 'log': ['ingest run 1']}\n")
    lam, name = floci.client("lambda"), floci.name("argus-test-dataset")
    lam.create_function(FunctionName=name, Runtime="python3.13", Handler="dataset.handler", Timeout=60,
                        Role="arn:aws:iam::000000000000:role/argus-test-lambda", Code={"ZipFile": buf.getvalue()})
    floci.on_cleanup(lambda: lam.delete_function(FunctionName=name))
    lam.get_waiter("function_active_v2").wait(FunctionName=name)
    seeded = []
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: {"dataset_function": name, "dataset_database": "argus_data"})
    monkeypatch.setattr(ops, "seed_dataset", lambda c, force=False: seeded.append(force))
    monkeypatch.setattr(ops, "REPORTS", tmp_path / "_dataset")
    ops.main(["dataset", "--force"])
    out = capsys.readouterr().out
    assert seeded == [True] and "ingest run 1" in out and "the database matches the dataset" in out
    kept = json.loads((tmp_path / "_dataset" / "aws.json").read_text(encoding="utf-8"))
    assert kept["target"] == "aws" and kept["sent"] == {"action": "ingest", "force": True} and kept["received_at"]
    with pytest.raises(SystemExit, match="did not load the dataset"):    # the stand-in fails without --force
        ops.main(["dataset"])
    assert seeded == [True, False] and "does NOT match" in capsys.readouterr().out
    assert json.loads((tmp_path / "_dataset" / "aws.json").read_text(encoding="utf-8"))["ok"] is False


def test_retrain_start_sends_the_consoles_options(monkeypatch, capsys):
    """`ops.py retrain start` offers what the console's Launch page offers: machine size, overrides, resume."""
    sent = []
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: {"retrain_function": "fn"})
    monkeypatch.setattr(ops, "invoke", lambda fn, payload, check=True: sent.append(payload) or {"ok": True})
    ops.retrain(None, "start", "smoke", "argus_r3", "", "n3-A100x2", ["pilot.max_steps=30"], True)
    assert sent[-1]["flavor"] == "n3-A100x2" and sent[-1]["overrides"] == ["pilot.max_steps=30"]
    assert sent[-1]["resume"] is True and sent[-1]["profile"] == "smoke"
    ops.retrain(None, "start", "prod", "argus_r4", "")
    assert not {"flavor", "overrides", "resume"} & set(sent[-1])           # the Lambda's defaults


def test_hf_token_stays_available_but_no_shipped_profile_requires_it():
    """No pilot model is gated any more, so setup must not stop a production run for a missing HF_TOKEN; the setting
    itself stays everywhere (a gated model may be added later): .env.example, the VM copy list, the Settings page."""
    root = ops.ROOT
    setup = (root / "deploy" / "hyperstack" / "setup_vm.sh").read_text(encoding="utf-8")
    assert "env_get HF_TOKEN" not in setup                    # no profile-wide requirement left in the VM setup
    assert "HF_TOKEN=" in (root / ".env.example").read_text(encoding="utf-8")
    assert '"HF_TOKEN"' in (root / "platform" / "app" / "features" / "settings" / "catalog.py").read_text(encoding="utf-8")
    import importlib.util
    spec = importlib.util.spec_from_file_location("hs_keys", root / "deploy" / "hyperstack" / "hs.py")
    hs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hs)
    assert "HF_TOKEN" in hs.VM_ENV_KEYS                       # still copied to the training VM when set


def test_handover_env_never_prints_the_upload_keys_secret(monkeypatch, capsys):
    """Bug: without --write it printed ARGUS_HANDOVER_KEY_SECRET to the screen (CLAUDE.md: never print secrets)."""
    monkeypatch.setattr(ops, "deployed_outputs", lambda c: {"model_bucket": "argus-test-models", "handover_key_id": "AKIATEST"})
    monkeypatch.setattr(ops, "tf_output_raw", lambda name: "s3cr3t-value-never-shown")
    monkeypatch.setenv("AWS_REGION", "ap-south-1")   # Ctx sets these; monkeypatch restores them afterwards
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    for k in ("TF_VAR_region", "TF_VAR_project", "TF_VAR_environment"):
        monkeypatch.setenv(k, "x")
    ops.handover_env(ops.Ctx(argparse.Namespace(region="ap-south-1", project="argus", environment="test",
                                                github_repo="")), write=False)
    out = capsys.readouterr().out
    assert "s3cr3t-value-never-shown" not in out
    assert "ARGUS_MODEL_BUCKET=argus-test-models" in out and "ARGUS_HANDOVER_KEY_ID=AKIATEST" in out
    assert "ARGUS_HANDOVER_KEY_SECRET=<hidden: use --write>" in out


def test_the_code_tarball_never_enters_a_skipped_folder(tmp_path, monkeypatch):
    """Bug: code_tar listed every file under training/ and stat-ed it before the skip check; files a container wrote
    in training/.hf_cache cannot be stat-ed from Windows (WinError 1920), so the console's training could not start
    after a laptop run. Skipped folders (model cache, runs, data) are not entered at all now."""
    from bundle import code_tar
    for rel in ("training/argus_ft/x.py", "training/.hf_cache/hub/blob", "training/outputs/r/model.bin",
                "training/data/raw/t.csv", "training/argus_ft/__pycache__/x.pyc"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    real = os.stat

    def stat(path, *a, **k):
        if any(s in str(path).replace("\\", "/") for s in ("/.hf_cache/", "/outputs/", "/data/")):
            raise OSError(1920, "The file cannot be accessed by the system", str(path))
        return real(path, *a, **k)
    monkeypatch.setattr(os, "stat", stat)
    with tarfile.open(fileobj=io.BytesIO(code_tar(tmp_path, ("training",))), mode="r:gz") as tar:
        assert tar.getnames() == ["training/argus_ft/x.py"]


def fake_deploy(monkeypatch, applies, requests=(), empty=True, left_empty=False):
    """ops.deploy with plan/apply/the GPU request replaced: `applies` is what each apply does (an exception to raise,
    or a result), `requests` what each lone GPU request answers (True: placed). `empty`: whether a failed apply leaves
    the fleet empty (no capacity); `left_empty`: an earlier run left it so. Returns the calls, in order."""
    calls, results, answers, fleet = [], iter(applies), iter(requests), {"empty": left_empty}
    monkeypatch.setattr(ops, "plan", lambda c, tag, replace=(): calls.append(
        "plan -replace" if replace == (ops.GPU_FLEET,) else "plan"))

    def apply(c, wait=True):
        calls.append("apply")
        r = next(results)
        if isinstance(r, BaseException):
            fleet["empty"] = empty
            raise r
        return r
    monkeypatch.setattr(ops, "apply", apply)
    monkeypatch.setattr(ops, "gpu_request", lambda c, tag: calls.append("gpu") or next(answers))
    monkeypatch.setattr(ops, "gpu_fleet_empty", lambda: fleet["empty"])
    monkeypatch.setattr(ops.time, "sleep", lambda s: None)
    return calls


def test_up_tries_again_while_no_listed_gpu_is_in_stock(monkeypatch):
    """Bug: g6/g5/g6e.xlarge sold out in turn in both zones; `up` failed and had to be run again by hand, each time
    for one type in one zone. Now the GPU is asked for again until a host is placed, then the rest is applied."""
    monkeypatch.setenv("ARGUS_GPU_WAIT_MIN", "60")
    calls = fake_deploy(monkeypatch, [SystemExit("NO_GPU_CAPACITY"), {"ok": 1}], requests=[False, False, True])
    assert ops.deploy(object(), "t1") == {"ok": 1}
    assert calls == ["plan", "apply", "gpu", "gpu", "gpu", "plan", "apply"]


def test_up_after_a_run_that_ran_out_of_time_asks_for_the_gpu_again(monkeypatch):
    """Bug: an `up` stopped while waiting left the fleet empty in the state; the next `up` planned it unchanged, so
    its postcondition (a host was placed) failed the plan itself before any retry. The first plan now replaces it."""
    monkeypatch.setenv("ARGUS_GPU_WAIT_MIN", "60")
    calls = fake_deploy(monkeypatch, [{"ok": 1}], left_empty=True)
    assert ops.deploy(object(), "t1") == {"ok": 1}
    assert calls == ["plan -replace", "apply"]
    calls = fake_deploy(monkeypatch, [SystemExit("NO_GPU_CAPACITY"), {"ok": 1}], requests=[True], left_empty=True)
    ops.deploy(object(), "t1")
    assert calls == ["plan -replace", "apply", "gpu", "plan", "apply"]          # after the GPU is placed: a plain plan


def test_a_retry_asks_for_the_gpu_alone_not_the_whole_stack(monkeypatch):
    """Bug: each retry re-ran init, the registries, the images and a whole plan (~3.5 min a round, the GPU asked for
    5 s of it), so a GPU that freed up for a minute was missed. A retry is now the fleet request alone, every 30 s."""
    monkeypatch.setenv("ARGUS_GPU_WAIT_MIN", "60")
    gpu_request = ops.gpu_request
    calls = fake_deploy(monkeypatch, [SystemExit("NO_GPU_CAPACITY"), {"ok": 1}], requests=[False] * 5 + [True])
    ops.deploy(object(), "t1")
    assert calls.count("plan") == 2 and calls.count("gpu") == 6
    assert ops.GPU_RETRY_S <= 30
    seen = {}
    monkeypatch.setattr(ops, "tf_vars", lambda c, tag: ["-var=image_tag=" + tag])
    monkeypatch.setattr(ops.subprocess, "run", lambda cmd, **k: seen.setdefault("cmd", cmd) and
                        subprocess.CompletedProcess(cmd, 1, "", "NO_GPU_CAPACITY: AWS has none ..."))
    assert gpu_request(object(), "t1") is False
    assert seen["cmd"][2:] == ["apply", "-auto-approve", "-input=false", f"-target={ops.GPU_FLEET}",
                               f"-replace={ops.GPU_FLEET}", "-var=image_tag=t1"]
    monkeypatch.setattr(ops.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "", ""))
    assert gpu_request(object(), "t1") is True
    monkeypatch.setattr(ops.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, "", "denied"))
    with pytest.raises(SystemExit, match="the GPU request failed"):                   # not a capacity failure: stop
        gpu_request(object(), "t1")


def test_up_does_not_retry_other_failures_or_past_its_wait(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_WAIT_MIN", "60")
    calls = fake_deploy(monkeypatch, [SystemExit("access denied")], empty=False)    # not a capacity failure
    with pytest.raises(SystemExit, match="access denied"):
        ops.deploy(object(), "t1")
    assert calls == ["plan", "apply"]
    monkeypatch.setenv("ARGUS_GPU_WAIT_MIN", "0")                                   # no time left to wait
    calls = fake_deploy(monkeypatch, [SystemExit("NO_GPU_CAPACITY")])
    with pytest.raises(SystemExit):
        ops.deploy(object(), "t1")
    assert calls == ["plan", "apply"]
    monkeypatch.setenv("ARGUS_GPU_WAIT_MIN", "1")                                   # waits, then gives up
    calls = fake_deploy(monkeypatch, [SystemExit("NO_GPU_CAPACITY")], requests=[False] * 100)
    clock = iter(range(0, 10_000, 10))
    monkeypatch.setattr(ops.time, "time", lambda: next(clock))
    with pytest.raises(SystemExit, match="NO_GPU_CAPACITY"):
        ops.deploy(object(), "t1")
    assert calls[:2] == ["plan", "apply"] and set(calls[2:]) == {"gpu"} and "plan" not in calls[2:]


def test_an_empty_gpu_fleet_is_told_apart_from_a_placed_one(monkeypatch):
    shown = {"text": ""}
    monkeypatch.setattr(ops, "run", lambda cmd, **k: shown["text"])
    assert not ops.gpu_fleet_empty()                                                # no fleet in the state
    shown["text"] = 'resource "aws_ec2_fleet" "gpu" {\n    fleet_instance_set = []\n}'
    assert ops.gpu_fleet_empty()
    shown["text"] = 'fleet_instance_set = [\n {\n instance_ids = [\n "i-0123456789abcdef0",\n ]\n }\n ]'
    assert not ops.gpu_fleet_empty()


def test_the_quota_check_names_the_gpu_types_this_deploy_may_get(monkeypatch):
    """Bug: the check said "the g6.xlarge GPU host" while TF_VAR_gpu_instance_type=g5.xlarge was deployed."""
    for k in ("TF_VAR_gpu_instance_type", "TF_VAR_gpu_instance_types"):
        monkeypatch.delenv(k, raising=False)
    assert ops.gpu_types_text("prod") == "g6.xlarge, g5.xlarge, g6e.xlarge"         # environments/prod.tfvars
    monkeypatch.setenv("TF_VAR_gpu_instance_types", '["g5.xlarge"]')
    assert ops.gpu_types_text("prod") == "g5.xlarge"
    monkeypatch.setenv("TF_VAR_gpu_instance_type", "g6e.xlarge")                    # a pin wins
    assert ops.gpu_types_text("prod") == "g6e.xlarge"
