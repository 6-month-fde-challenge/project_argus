"""The shell scripts (deploy/common.sh, deploy/compose/*.sh, deploy/hyperstack/*.sh) run for real under bash, with
stand-ins for the host's tools.

docker, tmux, curl and sudo are replaced by small stubs on PATH that record every call, so the scripts' own logic
(profile choice, .env handling, which services start or restart) is checked on every CI run, without a VM, a GPU or
Docker. `aws` is the real AWS CLI (deploy/tests/requirements.txt) behind a shim that records the call: uploads land in
Floci (fixture `floci`), and the shim refuses to run without it, so no test can reach real AWS. Linux / macOS only."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="bash scripts: Linux / macOS")
DEPLOY = Path(__file__).resolve().parents[1]
ROOT = DEPLOY.parent

DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$STUB_LOG"
case "$*" in
  info*) exit 0 ;;
  *"ps --services --status running"*) printf '%s\n' $RUNNING ; exit 0 ;;
  *"up -d"*explainer*) [ "${EXPLAINER_FAILS:-0}" = "1" ] && exit 1 ; exit 0 ;;
esac
exit 0
"""
LOGGER = """#!/usr/bin/env bash
echo "{name} $*" >> "$STUB_LOG"
{body}
"""


@pytest.fixture
def host(tmp_path):
    """A repository on a Linux host: the scripts, the two profiles, a .env, and stub tools first on PATH."""
    repo = tmp_path / "argus_solution"
    for sub in ("hyperstack", "compose"):
        shutil.copytree(DEPLOY / sub, repo / "deploy" / sub, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(DEPLOY / "common.sh", repo / "deploy" / "common.sh")
    (repo / "training" / "argus_ft").mkdir(parents=True)
    shutil.copy(ROOT / "training" / "argus_ft" / "run_status.py", repo / "training" / "argus_ft" / "run_status.py")
    configs = repo / "training" / "configs"
    configs.mkdir(parents=True)
    (configs / "base.yaml").write_text("run_name: argus_base\n")
    (configs / "prod_a100.yaml").write_text("extends: base.yaml\nrun_name: argus_prod_a100\n")
    (configs / "smoke.yaml").write_text("extends: base.yaml\nrun_name: smoke\ntest_run: true\n")
    (configs / "custom.yaml").write_text("extends: base.yaml\nrun_name: argus_custom\n")
    (repo / ".env").write_text("SUPABASE_URL=https://x.supabase.co\n")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    tools = {
        "docker": DOCKER,
        # a session exists after new-session (train.sh checks it started), or when TMUX_SESSION=0 says so
        "tmux": LOGGER.format(name="tmux", body='[ "$1" = "new-session" ] && touch "$STUB_LOG.tmux"; '
                                               'if [ "$1" = "has-session" ]; then [ -f "$STUB_LOG.tmux" ] && exit 0; '
                                               'exit "${TMUX_SESSION:-1}"; fi; exit 0'),
        "curl": LOGGER.format(name="curl", body='case "$*" in *v1/health*) echo \'{"scorer":"ok","status":"ok"}\' ;; esac; exit 0'),
        # the real AWS CLI, on Floci only: records the call (order, key), then runs it
        "aws": LOGGER.format(name="aws", body=(
            'echo "  key=${AWS_ACCESS_KEY_ID:-none}" >> "$STUB_LOG"\n'
            '[ -n "${AWS_ENDPOINT_URL:-}" ] || { echo "aws called outside Floci (fixture floci)" >&2; exit 97; }\n'
            f'exec {shutil.which("aws") or "false"} "$@"')),
        "sudo": '#!/usr/bin/env bash\nexec "$@"\n',
        "sleep": "#!/usr/bin/env bash\nexit 0\n",
    }
    for name, body in tools.items():
        f = stubs / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    log.write_text("")

    def run(script, *args, env=None):
        e = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(log), "HOME": str(tmp_path),
             "USER": os.environ.get("USER", "ubuntu"), **(env or {})}
        for k in ("PROFILE", "ARGUS_PROFILE", "UPLOAD_ONLY", "RUN_NAME", "NO_UPLOAD", "FORCE"):
            if k not in (env or {}):
                e.pop(k, None)
        r = subprocess.run(["bash", str(repo / "deploy" / script), *args], cwd=repo, env=e,
                           capture_output=True, text=True, timeout=60)
        return r, log.read_text()

    return repo, run


def bash(repo, script, env=None):
    e = {**os.environ, **(env or {})}
    for k in ("PROFILE", "ARGUS_PROFILE"):
        if k not in (env or {}):
            e.pop(k, None)
    return subprocess.run(["bash", "-c", f"source deploy/common.sh >/dev/null 2>&1 || true; {script}"], cwd=repo,
                          env=e, capture_output=True, text=True)


# ------------------------------------------------------------------ the profile: prod or smoke, never assumed
def test_no_profile_stops_and_explains_the_choices(host):
    repo, _ = host
    r = bash(repo, "resolve_profile")
    assert r.returncode == 1 and "Choose a profile" in r.stderr and "prod" in r.stderr and "never served" in r.stderr


def test_only_prod_and_smoke_and_the_saved_choice(host):
    repo, _ = host
    assert bash(repo, "resolve_profile", {"PROFILE": "smoke"}).stdout.strip() == "smoke"
    (repo / ".env").write_text("ARGUS_PROFILE=prod\n")
    assert bash(repo, "resolve_profile").stdout.strip() == "prod"                       # the saved choice
    assert bash(repo, "resolve_profile", {"PROFILE": "smoke"}).stdout.strip() == "smoke"  # a one-off wins
    for other in ("custom", "demo", "nope"):                                             # nothing else trains
        assert bash(repo, "resolve_profile", {"PROFILE": other}).returncode == 1


def test_profile_to_config_and_run(host):
    repo, _ = host
    r = bash(repo, 'echo "$(config_for_profile prod) $(run_for_profile prod) $(run_for_profile smoke)"')
    assert r.stdout.strip() == "prod_a100 argus_prod_a100 smoke"


def test_setup_and_train_refuse_to_guess_a_profile(host):
    _, run = host
    for script in ("hyperstack/setup_vm.sh", "hyperstack/train.sh"):
        r, _ = run(script)
        assert r.returncode != 0 and "Choose a profile" in r.stderr, script


# ------------------------------------------------------------------ .env helpers
def test_env_set_replaces_appends_and_keeps_the_file_private(host):
    repo, _ = host
    r = bash(repo, 'env_set A 1; env_set B 2; env_set A 3; echo "$(env_get A)/$(env_get B)"')
    assert r.stdout.strip().endswith("3/2")
    assert (repo / ".env").read_text().count("A=") == 1 and stat.S_IMODE((repo / ".env").stat().st_mode) == 0o600


# ------------------------------------------------------------------ compose/apply.sh: what restarts after a change
def test_apply_restarts_core_services_and_only_running_optional_ones(host):
    _, run = host
    r, calls = run("compose/apply.sh", "scoring", "stream", "platform", "redis",
                   env={"RUNNING": "scoring platform frontend redis"})
    assert r.returncode == 0, r.stderr
    started = [line.split("--no-deps", 1)[1].split() for line in calls.splitlines() if " up -d --no-deps" in line]
    assert started == [["scoring", "redis"], ["platform"]]       # stream is not running: left alone; platform last
    assert "stream is not running" in r.stdout


def test_apply_rejects_unknown_services(host):
    _, run = host
    r, _ = run("compose/apply.sh", "postgres")
    assert r.returncode != 0 and "unknown service" in r.stderr


# ------------------------------------------------------------------ compose/serve.sh
def make_run(repo, name, awq: bool, fp8: bool = True):
    d = repo / "training" / "outputs" / name
    for sub in ("pilot", "calibration"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    (d / "pilot" / "selected.json").write_text("{}")
    if fp8:
        (d / "scorer_student" / "fp8").mkdir(parents=True)
        (d / "calibration" / "scorer_student_fp8.json").write_text("{}")
    else:
        (d / "xgboost").mkdir()
        (d / "xgboost" / "model.json").write_text("{}")
        (d / "calibration" / "xgboost.json").write_text("{}")
    if awq:
        (d / "explainer_student" / "awq").mkdir(parents=True)
    (d / "report.json").write_text("{}")
    return d


def test_serve_starts_redis_and_the_scorer_before_the_api_and_survives_a_failing_explainer(host):
    repo, run = host
    make_run(repo, "argus_prod_a100", awq=True)
    r, calls = run("compose/serve.sh", "argus_prod_a100", env={"EXPLAINER_FAILS": "1"})
    assert r.returncode == 0, r.stderr + r.stdout
    ups = [line.split(" up -d ", 1)[1] for line in calls.splitlines() if " up -d " in line and "--profile serve" in line]
    assert ups == ["redis", "--force-recreate vllm-scorer", "--force-recreate scoring", "--force-recreate explainer"]
    assert "explanations come from templates" in r.stdout
    env = (repo / ".env").read_text()
    assert "RUN_NAME=argus_prod_a100" in env and "EXPLAINER_RUN=argus_prod_a100" in env and "REDIS_PASSWORD=" in env
    # a fresh Linux host: every required secret is generated (16+ characters, the two tokens different)
    values = dict(line.split("=", 1) for line in env.splitlines() if "=" in line)
    tokens = [values.get(k, "") for k in ("ARGUS_SCORING_TOKEN", "ARGUS_SCORING_ADMIN_TOKEN", "REDIS_PASSWORD")]
    assert all(len(t) >= 16 for t in tokens) and tokens[0] != tokens[1]
    assert not any(t in r.stdout + r.stderr for t in tokens)          # never printed


def test_serve_an_xgboost_run_without_explainer_starts_no_vllm(host):
    repo, run = host
    make_run(repo, "argus_xgb", awq=False, fp8=False)
    r, calls = run("compose/serve.sh", "argus_xgb")
    assert r.returncode == 0, r.stderr + r.stdout
    assert "stop vllm-scorer" in calls and "stop explainer" in calls
    assert not [line for line in calls.splitlines() if " up -d " in line and ("vllm-scorer" in line or line.endswith("explainer"))]


def test_serve_refuses_while_training_holds_the_gpu_unless_forced(host):
    repo, run = host
    make_run(repo, "argus_prod_a100", awq=False)
    r, _ = run("compose/serve.sh", "argus_prod_a100", env={"TMUX_SESSION": "0"})       # tmux 'train' exists
    assert r.returncode != 0 and "training is using the GPU" in r.stderr
    r, _ = run("compose/serve.sh", "argus_prod_a100", env={"TMUX_SESSION": "0", "FORCE": "1"})
    assert r.returncode == 0, r.stderr


def test_serve_refuses_a_run_that_cannot_serve(host):
    repo, run = host
    (repo / "training" / "outputs" / "half_done").mkdir(parents=True)
    r, _ = run("compose/serve.sh", "half_done")
    assert r.returncode != 0 and "no servable scorer" in r.stderr


# ------------------------------------------------------------------ hyperstack/train.sh: one run in tmux, then upload
def runner(repo):
    return (repo / "training" / "outputs" / "_logs" / ".train_runner.sh").read_text()


def test_train_runs_the_profile_in_tmux_and_uploads_when_the_handover_is_set(host):
    repo, run = host
    (repo / ".env").write_text("ARGUS_MODEL_BUCKET=b\nARGUS_HANDOVER_KEY_ID=k\nARGUS_HANDOVER_KEY_SECRET=s\n")
    r, calls = run("hyperstack/train.sh", env={"PROFILE": "prod"})
    assert r.returncode == 0, r.stderr
    assert any(line.startswith("tmux new-session") for line in calls.splitlines())
    text = runner(repo)
    assert "configs/prod_a100.yaml" in text and "upload.sh" in text and "argus_prod_a100" in text
    assert "finished with exit code" in text


def test_train_with_a_dated_run_name_and_without_upload(host):
    repo, run = host
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "argus_202612"})
    assert r.returncode == 0, r.stderr
    text = runner(repo)
    assert "run_name=argus_202612" in text and "upload.sh" not in text          # no hand-over settings: no upload
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "Bad Name"})
    assert r.returncode != 0 and "RUN_NAME" in r.stderr


def test_train_refuses_to_replace_a_running_session_unless_forced(host):
    _, run = host
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "smoke", "TMUX_SESSION": "0"})
    assert r.returncode != 0 and "in progress" in r.stderr


# ------------------------------------------------------------------ upload: files first, bundle.json last
def test_upload_only_sends_the_files_then_bundle_json_with_the_upload_only_key(host, floci):
    repo, run = host
    bucket = floci.bucket("argus-models")
    d = make_run(repo, "argus_prod_a100", awq=True)
    (d / "checkpoint-10").mkdir()
    (d / "checkpoint-10" / "optimizer.pt").write_text("x")
    (repo / ".env").write_text(f"ARGUS_MODEL_BUCKET={bucket}\nARGUS_HANDOVER_KEY_ID=AKIAHANDOVER\n"
                               "ARGUS_HANDOVER_KEY_SECRET=s3cret\nAWS_REGION=ap-south-1\n")
    r, calls = run("hyperstack/train.sh", "argus_prod_a100", env={"UPLOAD_ONLY": "1"})
    assert r.returncode == 0, r.stderr + r.stdout
    aws = [line for line in calls.splitlines() if line.startswith("aws ")]
    assert aws[0].startswith("aws s3 sync") and "--exclude bundle.json" in aws[0] and "*checkpoint-*" in aws[0]
    assert aws[-1].startswith("aws s3 cp") and f"s3://{bucket}/handover/argus_prod_a100/bundle.json" in aws[-1].split()
    assert "key=AKIAHANDOVER" in calls and "s3cret" not in r.stdout + r.stderr
    bundle = json.loads((d / "bundle.json").read_text())
    paths = {f["path"] for f in bundle["files"]}
    assert "report.json" in paths and not [p for p in paths if "checkpoint-" in p]
    # what actually reached S3 (Floci): every bundle file and bundle.json, never a checkpoint
    landed = {k.split("handover/argus_prod_a100/", 1)[1] for k in floci.keys(bucket, "handover/argus_prod_a100/")}
    assert landed == paths | {"bundle.json"}
    assert json.loads(floci.body(bucket, "handover/argus_prod_a100/bundle.json")) == bundle


def test_upload_through_the_aws_cli_image_passes_an_emulator_endpoint_on_and_nothing_else(host, tmp_path):
    """Without an installed AWS CLI, upload.sh runs amazon/aws-cli in Docker: the container sees only what is passed
    to it, so AWS_ENDPOINT_URL (Floci) must be passed too, or the upload would go to real AWS. Not set: not passed."""
    repo, run = host
    make_run(repo, "argus_prod_a100", awq=False)
    (repo / ".env").write_text("ARGUS_MODEL_BUCKET=b\nARGUS_HANDOVER_KEY_ID=k\nARGUS_HANDOVER_KEY_SECRET=s\n")
    bare = tmp_path / "no-aws-cli"                                    # the stubs, a python3, and no `aws`
    bare.mkdir()
    for f in (tmp_path / "bin").iterdir():
        if f.name != "aws":
            (bare / f.name).symlink_to(f)
    (bare / "python3").symlink_to(sys.executable)
    path = f"{bare}:/usr/bin:/bin"
    r, calls = run("hyperstack/upload.sh", "argus_prod_a100", env={"PATH": path, "AWS_ENDPOINT_URL": "http://floci:4566"})
    assert r.returncode == 0, r.stderr
    docker = [x for x in calls.splitlines() if x.startswith("docker run") and "amazon/aws-cli" in x]
    assert len(docker) == 2 and all("-e AWS_ENDPOINT_URL=http://floci:4566" in x for x in docker)
    (tmp_path / "calls.log").write_text("")
    r, calls = run("hyperstack/upload.sh", "argus_prod_a100", env={"PATH": path, "AWS_ENDPOINT_URL": ""})
    assert r.returncode == 0, r.stderr
    assert "amazon/aws-cli" in calls and "AWS_ENDPOINT_URL" not in calls


def load_hs(monkeypatch, root):
    import importlib.util
    spec = importlib.util.spec_from_file_location("hs_under_test", DEPLOY / "hyperstack" / "hs.py")
    hs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hs)
    monkeypatch.setattr(hs, "ROOT", root)
    return hs


def test_hs_handover_uploads_this_machines_copy_with_bundle_json(host, floci, monkeypatch):
    """`hs.py handover <run>` (the laptop copy -> the hand-over prefix) with the real AWS CLI, into Floci."""
    repo, _ = host
    bucket = floci.bucket("argus-models")
    make_run(repo, "argus_t2", awq=False)
    for k, v in {"ARGUS_MODEL_BUCKET": bucket, "ARGUS_HANDOVER_KEY_ID": "AKIAHANDOVER",
                 "ARGUS_HANDOVER_KEY_SECRET": "s3cret"}.items():
        monkeypatch.setenv(k, v)
    hs = load_hs(monkeypatch, repo)
    hs.handover("argus_t2")
    bundle = json.loads((repo / "training" / "outputs" / "argus_t2" / "bundle.json").read_text())
    landed = {k.split("handover/argus_t2/", 1)[1] for k in floci.keys(bucket, "handover/argus_t2/")}
    assert landed == {f["path"] for f in bundle["files"]} | {"bundle.json"}


def test_hs_aws_cli_image_gets_the_emulator_endpoint_only_when_set(monkeypatch, tmp_path):
    hs = load_hs(monkeypatch, tmp_path)
    monkeypatch.setattr(hs.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://floci:4566")
    cli = hs.aws_cli()
    assert cli[:3] == ["docker", "run", "--rm"] and "AWS_ENDPOINT_URL" in cli and "AWS_ACCESS_KEY_ID" in cli
    monkeypatch.delenv("AWS_ENDPOINT_URL")
    assert "AWS_ENDPOINT_URL" not in hs.aws_cli()


def test_upload_needs_the_handover_settings_and_a_finished_run(host):
    repo, run = host
    r, _ = run("hyperstack/upload.sh", "argus_prod_a100")
    assert r.returncode != 0 and "no finished run" in r.stderr
    make_run(repo, "argus_prod_a100", awq=False)
    r, _ = run("hyperstack/upload.sh", "argus_prod_a100")
    assert r.returncode != 0 and "handover-env" in r.stderr


def test_bundle_verify_catches_a_changed_file(host):
    repo, _ = host
    d = make_run(repo, "argus_prod_a100", awq=False)
    py = sys.executable
    assert subprocess.run([py, "deploy/hyperstack/bundle.py", str(d)], cwd=repo, capture_output=True).returncode == 0
    assert subprocess.run([py, "deploy/hyperstack/bundle.py", str(d), "--verify"], cwd=repo,
                          capture_output=True).returncode == 0
    (d / "report.json").write_text('{"changed": true}')
    assert subprocess.run([py, "deploy/hyperstack/bundle.py", str(d), "--verify"], cwd=repo,
                          capture_output=True).returncode != 0


# ------------------------------------------------------------------ laptop wrappers -> hs.py
def test_pipeline_wrapper_needs_a_profile_and_passes_keep_vm(host, tmp_path):
    repo, run = host
    r, _ = run("hyperstack/pipeline.sh")
    assert r.returncode != 0 and "Choose a profile" in r.stderr
    fake = repo / "deploy" / "hyperstack" / "hs.py"
    fake.write_text("import sys, os; open(os.environ['STUB_LOG'], 'a').write('hs ' + ' '.join(sys.argv[1:]) + '\\n')\n")
    r, calls = run("hyperstack/pipeline.sh", env={"PROFILE": "smoke", "KEEP_VM": "1", "RUN_NAME": "argus_t1"})
    assert r.returncode == 0, r.stderr
    assert "hs pipeline --profile smoke --keep-vm --run-name argus_t1" in calls
    r, calls = run("hyperstack/bundle.sh", "download", "argus_t1")
    assert "hs download argus_t1" in calls


def test_the_local_test_command_runs_the_deploy_tests_on_the_whole_checkout_as_ci_does():
    """The deploy tests read training/argus_ft/run_status.py, stream/ and docker-compose.yml: `argus.ps1 test` once
    mounted deploy/ alone, and 21 of them failed there while CI (the whole checkout) passed."""
    ps1 = (ROOT / "argus.ps1").read_text(encoding="utf-8")
    line = next(x for x in ps1.splitlines() if "deploy/tests" in x and "pytest" in x)
    assert ':/repo:ro' in line and "-w /repo " in line and "/deploy:/deploy" not in line
    assert "deploy/tests/requirements.txt" in line and "ARGUS_FLOCI_URL" in ps1
    assert "deploy/tests" in (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
