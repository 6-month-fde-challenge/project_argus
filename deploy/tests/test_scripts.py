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
  *"compose run"*trainer*) exit "${TRAIN_EXIT:-0}" ;;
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
    for name in ("run_status.py", "bundle.py"):     # deploy/hyperstack/bundle.py loads both by path
        shutil.copy(ROOT / "training" / "argus_ft" / name, repo / "training" / "argus_ft" / name)
    configs = repo / "training" / "configs"
    configs.mkdir(parents=True)
    (configs / "base.yaml").write_text("run_name: argus_base\n")
    (configs / "prod.yaml").write_text("extends: base.yaml\nrun_name: argus_prod\n")
    (configs / "smoke.yaml").write_text("extends: base.yaml\nrun_name: smoke\ntest_run: true\n")
    (configs / "custom.yaml").write_text("extends: base.yaml\nrun_name: argus_custom\n")
    (repo / ".env").write_text("ARGUS_UI_PORT=3000\n")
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
        for k in ("PROFILE", "ARGUS_PROFILE", "UPLOAD_ONLY", "RUN_NAME", "NO_UPLOAD", "FORCE", "RESUME"):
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


def test_prod_smoke_or_an_existing_profile_and_the_saved_choice(host):
    """Operations offered every saved profile (custom.yaml) while the scripts refused all but prod and smoke: now a
    profile trains when its file exists. base (the shared settings, not a run) and unknown names never do."""
    repo, _ = host
    assert bash(repo, "resolve_profile", {"PROFILE": "smoke"}).stdout.strip() == "smoke"
    (repo / ".env").write_text("ARGUS_PROFILE=prod\n")
    assert bash(repo, "resolve_profile").stdout.strip() == "prod"                       # the saved choice
    assert bash(repo, "resolve_profile", {"PROFILE": "smoke"}).stdout.strip() == "smoke"  # a one-off wins
    assert bash(repo, "resolve_profile", {"PROFILE": "custom"}).stdout.strip() == "custom"
    for other in ("base", "prod_a100", "demo", "nope", "../custom", "-x"):
        assert bash(repo, "resolve_profile", {"PROFILE": other}).returncode == 1, other


def test_profile_to_config_and_run(host):
    repo, _ = host
    r = bash(repo, 'echo "$(config_for_profile prod) $(run_for_profile prod) $(run_for_profile smoke)"')
    assert r.stdout.strip() == "prod argus_prod smoke"


def test_setup_vm_keeps_containers_on_the_gpu_across_a_systemd_reload():
    """Bug (console run argus_smoke_live): a systemd reload mid-run cut the training container off the GPU. setup_vm.sh
    creates NVIDIA's /dev/char symlinks (their fix for the systemd cgroup driver) before the GPU check, and stops the
    automatic-update timers (an upgrade reloads systemd) without disabling them (disabling reloads too)."""
    text = (DEPLOY / "hyperstack" / "setup_vm.sh").read_text(encoding="utf-8")
    links = text.index("nvidia-ctk system create-dev-char-symlinks --create-all")
    assert text.index("nvidia-ctk runtime configure") < links < text.index("--gpus all nvidia/cuda")
    timers = text.index("systemctl stop apt-daily.timer apt-daily-upgrade.timer")
    assert timers < text.index("$APT update")
    assert "systemctl disable" not in text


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
    make_run(repo, "argus_prod", awq=True)
    r, calls = run("compose/serve.sh", "argus_prod", env={"EXPLAINER_FAILS": "1"})
    assert r.returncode == 0, r.stderr + r.stdout
    ups = [line.split(" up -d ", 1)[1] for line in calls.splitlines() if " up -d " in line and "--profile serve" in line]
    assert ups == ["redis", "--force-recreate vllm-scorer", "--force-recreate scoring", "--force-recreate explainer"]
    assert "explanations come from templates" in r.stdout
    env = (repo / ".env").read_text()
    assert "RUN_NAME=argus_prod" in env and "EXPLAINER_RUN=argus_prod" in env and "REDIS_PASSWORD=" in env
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
    make_run(repo, "argus_prod", awq=False)
    r, _ = run("compose/serve.sh", "argus_prod", env={"TMUX_SESSION": "0"})       # tmux 'train' exists
    assert r.returncode != 0 and "training is using the GPU" in r.stderr
    r, _ = run("compose/serve.sh", "argus_prod", env={"TMUX_SESSION": "0", "FORCE": "1"})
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
    assert "configs/prod.yaml" in text and "upload.sh" in text and "argus_prod" in text
    assert "finished with exit code" in text


def test_train_with_a_dated_run_name_and_without_upload(host):
    repo, run = host
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "argus_202612"})
    assert r.returncode == 0, r.stderr
    text = runner(repo)
    assert "run_name=argus_202612" in text and "upload.sh" not in text          # no hand-over settings: no upload
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "Bad Name"})
    assert r.returncode != 0 and "RUN_NAME" in r.stderr


def test_train_resumes_only_a_run_that_has_finished_stages(host):
    repo, run = host
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "argus_202612", "RESUME": "1"})
    assert r.returncode != 0 and "nothing to resume" in r.stderr
    make_run(repo, "argus_202612", awq=False)
    r, _ = run("hyperstack/train.sh", "--set", "pilot.max_steps=5",
               env={"PROFILE": "prod", "RUN_NAME": "argus_202612", "RESUME": "1"})
    assert r.returncode == 0, r.stderr
    assert "run_name=argus_202612 --resume --set pilot.max_steps=5" in runner(repo)
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "custom", "FORCE": "1"})          # a custom profile trains too
    assert r.returncode == 0, r.stderr
    assert "configs/custom.yaml" in runner(repo)


def test_a_run_that_failed_half_way_keeps_its_finished_stages_and_is_never_registered(host, floci):
    """Before, a run with a report.json was uploaded (bundle.json -> registered) even when training failed. Now a
    failed run goes to handover/<run>/partial.tar (to resume it), never bundle.json, and FAILED is reported."""
    import io
    import tarfile
    repo, run = host
    bucket = floci.bucket("argus-models")
    (repo / ".env").write_text(f"ARGUS_MODEL_BUCKET={bucket}\nARGUS_HANDOVER_KEY_ID=AKIAHANDOVER\n"
                               "ARGUS_HANDOVER_KEY_SECRET=s3cret\nAWS_REGION=ap-south-1\n")
    d = make_run(repo, "argus_202612", awq=False, fp8=False)
    (d / "checkpoint-10").mkdir()
    (d / "checkpoint-10" / "optimizer.pt").write_text("x")
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "argus_202612"})
    assert r.returncode == 0, r.stderr
    r, calls = run("../training/outputs/_logs/.train_runner.sh", env={"TRAIN_EXIT": "3"})
    keys = floci.keys(bucket, "handover/argus_202612/")
    assert "handover/argus_202612/partial.tar" in keys and "handover/argus_202612/FAILED" in keys
    assert "handover/argus_202612/bundle.json" not in keys and "upload.sh" not in calls
    names = tarfile.open(fileobj=io.BytesIO(floci.body(bucket, "handover/argus_202612/partial.tar"))).getnames()
    assert "argus_202612/report.json" in names and "argus_202612/xgboost/model.json" in names
    assert not [n for n in names if "checkpoint-" in n]
    assert "key=AKIAHANDOVER" in calls and "s3cret" not in calls


def test_the_runner_gives_the_run_to_this_user_before_the_bundle_and_upload(host):
    """Bug: the trainer (root) saved model files 0600; after a whole training on a Hyperstack VM, bundle.py (as ubuntu)
    hit Permission denied on adapter_model.safetensors and nothing was uploaded. The runner chowns the run to this user
    (through the training image, so no sudo is needed) before the log copy, the bundle and the upload."""
    repo, run = host
    (repo / ".env").write_text("ARGUS_MODEL_BUCKET=b\nARGUS_HANDOVER_KEY_ID=k\nARGUS_HANDOVER_KEY_SECRET=s\n")
    make_run(repo, "argus_202612", awq=False)
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "argus_202612"})
    assert r.returncode == 0, r.stderr
    text = runner(repo)
    chown = next(line for line in text.splitlines() if "--entrypoint chown" in line)
    assert f"-R {os.getuid()}:{os.getgid()} /o" in chown and "training/outputs/argus_202612:/o" in chown
    chown_at = text.index("--entrypoint chown")
    assert chown_at < text.index("bash deploy/hyperstack/upload.sh") and chown_at < text.index("\n[ -d training/outputs/argus_202612 ] && cp ")
    r, calls = run("../training/outputs/_logs/.train_runner.sh", env={"TRAIN_EXIT": "0"})
    assert "--entrypoint chown argus-training:latest -R" in calls          # it ran, through the stubbed docker


def test_upload_partial_refuses_a_bad_name_or_a_run_without_report(host):
    repo, run = host
    (repo / ".env").write_text("ARGUS_MODEL_BUCKET=b\nARGUS_HANDOVER_KEY_ID=k\nARGUS_HANDOVER_KEY_SECRET=s\n")
    r, calls = run("hyperstack/upload_partial.sh", "Bad Name")
    assert r.returncode != 0 and "run:" in r.stderr
    r, calls = run("hyperstack/upload_partial.sh", "argus_none")
    assert r.returncode != 0 and "report.json missing" in r.stderr and "aws " not in calls


def test_upload_partial_through_the_aws_cli_image_reaches_the_emulator_on_its_network(host, tmp_path):
    """Bug: without an installed AWS CLI, upload_partial.sh passed AWS_ENDPOINT_URL but not the emulator's Docker
    network, so a failed run's finished stages could not reach Floci in the rehearsal (handover_cli.sh did)."""
    repo, run = host
    make_run(repo, "argus_202612", awq=False)
    (repo / ".env").write_text("ARGUS_MODEL_BUCKET=b\nARGUS_HANDOVER_KEY_ID=k\nARGUS_HANDOVER_KEY_SECRET=s\n")
    bare = tmp_path / "no-aws-cli"
    bare.mkdir()
    for f in (tmp_path / "bin").iterdir():
        if f.name != "aws":
            (bare / f.name).symlink_to(f)
    (bare / "python3").symlink_to(sys.executable)
    path = f"{bare}:/usr/bin:/bin"
    for endpoint, network, want in (("http://aws:4566", "argus_solution_default", "--network argus_solution_default"),
                                     ("http://aws:4566", "", None), ("", "argus_solution_default", None)):
        (tmp_path / "calls.log").write_text("")
        r, calls = run("hyperstack/upload_partial.sh", "argus_202612",
                       env={"PATH": path, "AWS_ENDPOINT_URL": endpoint, "ARGUS_AWS_CLI_NETWORK": network})
        assert r.returncode == 0, r.stderr
        docker = [x for x in calls.splitlines() if x.startswith("docker run") and "amazon/aws-cli" in x]
        assert len(docker) == 1
        assert (want in docker[0]) if want else ("--network" not in docker[0])


def test_train_refuses_to_replace_a_running_session_unless_forced(host):
    _, run = host
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "smoke", "TMUX_SESSION": "0"})
    assert r.returncode != 0 and "in progress" in r.stderr


def test_a_failed_training_reports_failed_to_the_handover_and_a_good_one_does_not(host, floci):
    """The runner tmux executes: training exits 3 and leaves no report -> handover/<run>/FAILED holds the exit code
    and the log's last lines (the retrain Lambda's reaper deletes the VM on it). Exit 0 -> nothing is reported."""
    repo, run = host
    bucket = floci.bucket("argus-models")
    (repo / ".env").write_text(f"ARGUS_MODEL_BUCKET={bucket}\nARGUS_HANDOVER_KEY_ID=AKIAHANDOVER\n"
                               "ARGUS_HANDOVER_KEY_SECRET=s3cret\nAWS_REGION=ap-south-1\n")
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "argus_202612"})
    assert r.returncode == 0, r.stderr
    assert "report_failure.sh" in runner(repo)
    for exit_code, expect in (("0", False), ("3", True)):
        r, calls = run("../training/outputs/_logs/.train_runner.sh", env={"TRAIN_EXIT": exit_code})
        log = (repo / "training" / "outputs" / "_logs" / "train.log").read_text()
        assert f"finished with exit code {exit_code}" in log
        assert ("handover/argus_202612/FAILED" in floci.keys(bucket, "handover/")) is expect
    body = floci.body(bucket, "handover/argus_202612/FAILED").decode()
    assert "run: argus_202612" in body and "exit code: 3" in body and "compose run" in body   # the log's lines
    assert "key=AKIAHANDOVER" in calls and not (repo / "training" / "outputs" / "_logs" / "failure").exists()


def test_a_run_reports_its_progress_live_and_keeps_its_training_log(host, floci):
    """While training, live_upload.sh sends events.jsonl, report.json and the log to handover/<run>/live/ (the AWS
    console shows them); at the end the log is also put into the run folder, so it travels with the bundle."""
    repo, run = host
    bucket = floci.bucket("argus-models")
    (repo / ".env").write_text(f"ARGUS_MODEL_BUCKET={bucket}\nARGUS_HANDOVER_KEY_ID=AKIAHANDOVER\n"
                               "ARGUS_HANDOVER_KEY_SECRET=s3cret\nAWS_REGION=ap-south-1\n")
    r, _ = run("hyperstack/train.sh", env={"PROFILE": "prod", "RUN_NAME": "argus_202612"})
    assert r.returncode == 0, r.stderr
    text = runner(repo)
    assert "live_upload.sh argus_202612 --loop" in text and text.index("--loop") < text.index("compose")
    assert text.index('kill "$live"') < text.index("upload.sh argus_202612 2>&1")       # final progress, then bundle
    d = repo / "training" / "outputs" / "argus_202612"
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text('{"type": "train_step", "data": {"loss": 0.5}}\n')
    run("../training/outputs/_logs/.train_runner.sh", env={"TRAIN_EXIT": "0"})
    live = {k.rsplit("/", 1)[1]: floci.body(bucket, k) for k in floci.keys(bucket, "handover/argus_202612/live/")}
    assert set(live) == {"events.jsonl", "train.log"} and b'"loss": 0.5' in live["events.jsonl"]
    assert (d / "train.log").exists() and "compose run" in (d / "train.log").read_text()
    assert [p.name for p in (repo / "training" / "outputs" / "_logs").iterdir() if p.name.startswith("live_")] == []


def test_live_upload_refuses_a_bad_name_and_needs_the_handover(host):
    _, run = host
    r, calls = run("hyperstack/live_upload.sh", "Bad Name")
    assert r.returncode != 0 and "run" in r.stderr and "aws " not in calls
    r, calls = run("hyperstack/live_upload.sh", "argus_x")
    assert r.returncode != 0 and "ARGUS_HANDOVER_KEY_ID" in r.stderr and "aws " not in calls


def test_the_console_sync_shows_live_runs_and_keeps_them_until_registered(floci, tmp_path):
    """templates/outputs_sync.sh (the console's outputs-sync container) with the real AWS CLI on Floci: a run still
    training (handover/<run>/live/) appears in the outputs folder and survives the models/ sync's --delete; once
    registered (models/<run>/bundle.json) the models/ copy takes over."""
    bucket = floci.bucket("argus-models")
    floci.put(bucket, "models/argus_old/report.json", b'{"stages": {}}')
    floci.put(bucket, "models/argus_old/bundle.json", b"{}")
    floci.put(bucket, "handover/argus_new/live/events.jsonl", b'{"type": "run_start"}\n')
    floci.put(bucket, "handover/argus_new/live/train.log", b"=== [5/17] pilot\n")
    floci.put(bucket, "handover/argus_new/model.bin", b"never synced to the console")
    script = (DEPLOY / "terraform" / "modules" / "services" / "templates" / "outputs_sync.sh").read_text().replace("$${", "${")
    out, live = tmp_path / "outputs", tmp_path / "live"
    env = {**os.environ, "BUCKET": bucket, "OUT": str(out), "LIVE": str(live), "ONCE": "1"}

    def sync():
        r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr

    sync()
    assert (out / "argus_old" / "report.json").exists()
    assert (out / "argus_new" / "events.jsonl").read_text() == '{"type": "run_start"}\n'
    assert (out / "argus_new" / "train.log").exists() and not (out / "argus_new" / "model.bin").exists()
    sync()                                                         # a second round: the live run is still there
    assert (out / "argus_new" / "events.jsonl").exists()
    assert not [p for p in (out / "argus_new").iterdir() if p.name.startswith(".")]   # no half-written copies
    # registered: the registrar copied the bundle to models/ and removed the hand-over copy
    floci.put(bucket, "models/argus_new/events.jsonl", b'{"type": "run_end"}\n')
    floci.put(bucket, "models/argus_new/bundle.json", b"{}")
    s3 = floci.client("s3")
    for k in floci.keys(bucket, "handover/"):
        s3.delete_object(Bucket=bucket, Key=k)
    sync()
    assert (out / "argus_new" / "events.jsonl").read_text() == '{"type": "run_end"}\n'


def test_the_console_sync_brings_the_newest_datasets_reference_files_only(floci, tmp_path):
    """On AWS the console has no training/data: its Dataset page and the scoring samples read the dataset's reference
    files and validation transactions, which the outputs-sync container copies from the data bucket (newest version)."""
    models, data = floci.bucket("argus-models"), floci.bucket("argus-data")
    for key in ("dataset/1.0.0/data/manifest.json", "dataset/1.0.0/data/quality_report.json",
                "dataset/1.0.0/data/DATA_CARD.md", "dataset/1.0.0/data/parquet/transactions/validation/part-00001.parquet",
                "dataset/1.0.0/data/parquet/transactions/train/part-00001.parquet",
                "dataset/1.0.0/data/tables/labels/train/part-00001.csv.gz",
                "dataset/1.0.0/data/training/sft/train/part-00001.jsonl.gz"):
        floci.put(data, key, b"v1.0.0")
    floci.put(data, "dataset/0.9.0/data/manifest.json", b"v0.9.0")
    floci.put(data, "dataset/argus-sample-data.tar.gz", b"archive")
    script = (DEPLOY / "terraform" / "modules" / "services" / "templates" / "outputs_sync.sh").read_text().replace("$${", "${")
    out, raw = tmp_path / "outputs", tmp_path / "data" / "raw"
    env = {**os.environ, "BUCKET": models, "DATA_BUCKET": data, "OUT": str(out), "DATA": str(tmp_path / "data"),
           "LIVE": str(tmp_path / "live"), "ONCE": "1"}
    r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    got = sorted(p.relative_to(raw).as_posix() for p in raw.rglob("*") if p.is_file())
    assert got == ["DATA_CARD.md", "manifest.json", "parquet/transactions/validation/part-00001.parquet",
                   "quality_report.json"]
    assert (raw / "manifest.json").read_bytes() == b"v1.0.0"                 # the newest version
    env.pop("DATA_BUCKET")                                                   # no data bucket set: nothing else changes
    r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr


def test_the_console_sync_shows_the_dataset_version_the_database_loads(floci, tmp_path):
    """dataset/current.json names the version in the database; after a rollback to an older version the console's
    Dataset page must show that one, not the highest version folder still in the bucket."""
    models, data = floci.bucket("argus-models"), floci.bucket("argus-data")
    floci.put(data, "dataset/1.0.0/data/manifest.json", b"v1.0.0")
    floci.put(data, "dataset/0.9.0/data/manifest.json", b"v0.9.0")
    floci.put(data, "dataset/current.json", json.dumps({"dataset_id": "argus", "version": "0.9.0",
                                                        "prefix": "dataset/0.9.0/data/"}).encode())
    script = (DEPLOY / "terraform" / "modules" / "services" / "templates" / "outputs_sync.sh").read_text().replace("$${", "${")
    env = {**os.environ, "BUCKET": models, "DATA_BUCKET": data, "OUT": str(tmp_path / "outputs"),
           "DATA": str(tmp_path / "data"), "LIVE": str(tmp_path / "live"), "ONCE": "1"}
    r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "data" / "raw" / "manifest.json").read_bytes() == b"v0.9.0"


def test_the_consoles_approvals_jobs_and_change_log_survive_a_new_task(floci, tmp_path):
    """Bug: the platform's state (approvals.json, jobs.json, changes.jsonl) lived only on the task's own disk, so every
    redeploy (each `up` rolls the console) or Fargate Spot replacement emptied the approval queue and the change log.
    The outputs-sync container saves it to console-state/ (each round, never --delete); the state-restore container
    of the next task brings it back, with the real AWS CLI on Floci."""
    import re
    models = floci.bucket("argus-models")
    script = (DEPLOY / "terraform" / "modules" / "services" / "templates" / "outputs_sync.sh").read_text().replace("$${", "${")
    ecs = (DEPLOY / "terraform" / "modules" / "services" / "main.tf").read_text(encoding="utf-8")
    parts = re.search(r'name\s*=\s*"state-restore".*?command = \[join\(" ", \["(.*?)",\s*"(.*?)"\]\)\]', ecs, re.S)
    restore = " ".join(parts.groups()).replace('\\"', '"')
    old = tmp_path / "state"
    (old / "ops").mkdir(parents=True)
    (old / "approvals.json").write_text('{"items": [{"id": "a1", "status": "pending"}]}')
    (old / "changes.jsonl").write_text('{"what": "thresholds", "by": "test-requester"}\n')
    (old / "jobs.json").write_text("{}")
    (old / "ops" / "heartbeat.json").write_text("{}")
    env = {**os.environ, "BUCKET": models, "OUT": str(tmp_path / "out"), "LIVE": str(tmp_path / "live"),
           "STATE": str(old), "ONCE": "1"}
    r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert floci.keys(models, "console-state/") == ["console-state/approvals.json", "console-state/changes.jsonl",
                                                    "console-state/jobs.json"]
    new = tmp_path / "new"
    new.mkdir()
    r = subprocess.run(["sh", "-c", restore.replace("/workspace/state/", f"{new.as_posix()}/")],
                       env={**os.environ, "BUCKET": models}, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert (new / "approvals.json").read_text() == '{"items": [{"id": "a1", "status": "pending"}]}'
    assert (new / "changes.jsonl").read_text().startswith('{"what": "thresholds"')
    # a task that starts with nothing saved never erases the history (no --delete)
    (old / "approvals.json").unlink()
    r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert "console-state/approvals.json" in floci.keys(models, "console-state/")
    # nothing saved yet (a first deploy): the restore succeeds with an empty folder, so the console starts
    r = subprocess.run(["sh", "-c", restore.replace("/workspace/state/", f"{(tmp_path / 'first').as_posix()}/")],
                       env={**os.environ, "BUCKET": floci.bucket("argus-empty")}, capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 0, r.stderr


def test_the_console_starts_only_after_its_state_is_restored_and_may_write_only_that_prefix():
    ecs = (DEPLOY / "terraform" / "modules" / "services" / "main.tf").read_text(encoding="utf-8")
    task = ecs[ecs.index('resource "aws_ecs_task_definition" "console"'):ecs.index('resource "aws_ecs_service" "console"')]
    assert task.index('name       = "state-restore"') < task.index('name       = "outputs-sync"') \
        < task.index('name        = "platform"')
    assert task.count('dependsOn        = [{ containerName = "state-restore", condition = "SUCCESS" }]') == 2
    assert '{ name = "STATE", value = "/workspace/state" }' in task
    grant = '{ Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${var.models_bucket.arn}/console-state/*" }'
    assert ecs.count(grant) == 1 and ecs.count("console-state/*") == 1      # its own prefix, in the console role only
    assert "--delete" not in ecs[ecs.index('name       = "state-restore"'):ecs.index('name       = "outputs-sync"')]


def test_the_gpu_host_moves_complete_audit_chunks_to_the_audit_bucket(floci, tmp_path):
    """FR-API-03 / NFR-11: refresh.sh's upload_audit, with the real AWS CLI on Floci: the finished chunks of the audit
    log go to scoring-audit/<instance id>/ with their date folders and leave the host; a chunk still being written
    (.partial) and the offsets (state.json) stay."""
    import re
    bucket = floci.bucket("argus-audit", versioned=True)
    tpl = (DEPLOY / "terraform" / "modules" / "gpu_host" / "templates" / "gpu_refresh.sh.tftpl").read_text()
    upload = re.search(r"^upload_audit\(\) \{.*?^\}$", tpl, re.S | re.M).group(0).replace("$${", "${")
    spool = tmp_path / "archive"
    day = spool / "year=2026" / "month=12" / "day=20"
    day.mkdir(parents=True)
    (day / "20261220T103000Z-11-0.jsonl.gz").write_bytes(b"chunk")
    (day / "20261220T103500Z-11-5.jsonl.gz.partial").write_bytes(b"half")
    (spool / "state.json").write_text("{}")
    script = (f'AUDIT_BUCKET={bucket}\nawsr() {{ aws "$@"; }}\nlog() {{ echo "$*" >&2; }}\n'
              f'instance_id() {{ echo i-0test; }}\n{upload}\nupload_audit "{spool.as_posix()}"\n')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "failed" not in r.stderr, r.stderr
    assert floci.keys(bucket) == ["scoring-audit/i-0test/year=2026/month=12/day=20/20261220T103000Z-11-0.jsonl.gz"]
    assert floci.body(bucket, floci.keys(bucket)[0]) == b"chunk"
    left = sorted(p.relative_to(spool).as_posix() for p in spool.rglob("*") if p.is_file())
    assert left == ["state.json", "year=2026/month=12/day=20/20261220T103500Z-11-5.jsonl.gz.partial"]


def test_the_console_reads_live_folders_only_never_a_hand_over():
    ecs = (DEPLOY / "terraform" / "modules" / "services" / "main.tf").read_text(encoding="utf-8")
    assert 'arn}/handover/*/live/*" }' in ecs and 'templatefile("${path.module}/templates/outputs_sync.sh", {})' in ecs
    assert ecs.count("/handover/") == 1


def test_report_failure_refuses_success_and_bad_names_and_needs_the_handover(host):
    repo, run = host
    (repo / ".env").write_text("ARGUS_MODEL_BUCKET=b\nARGUS_HANDOVER_KEY_ID=k\nARGUS_HANDOVER_KEY_SECRET=s\n")
    for args, msg in ((("argus_x", "0"), "exit code"), (("Bad Name", "2"), "run"), (("argus_x", "x"), "exit code")):
        r, calls = run("hyperstack/report_failure.sh", *args)
        assert r.returncode != 0 and msg in r.stderr and "aws " not in calls
    (repo / ".env").write_text("ARGUS_UI_PORT=3000\n")
    r, _ = run("hyperstack/report_failure.sh", "argus_x", "2")
    assert r.returncode != 0 and "ARGUS_HANDOVER_KEY_ID" in r.stderr
    assert not (repo / "training" / "outputs" / "_logs" / "failure").exists()      # nothing left behind


# ------------------------------------------------------------------ upload: files first, bundle.json last
def test_upload_only_sends_the_files_then_bundle_json_with_the_upload_only_key(host, floci):
    repo, run = host
    bucket = floci.bucket("argus-models")
    d = make_run(repo, "argus_prod", awq=True)
    (d / "checkpoint-10").mkdir()
    (d / "checkpoint-10" / "optimizer.pt").write_text("x")
    (repo / ".env").write_text(f"ARGUS_MODEL_BUCKET={bucket}\nARGUS_HANDOVER_KEY_ID=AKIAHANDOVER\n"
                               "ARGUS_HANDOVER_KEY_SECRET=s3cret\nAWS_REGION=ap-south-1\n")
    r, calls = run("hyperstack/train.sh", "argus_prod", env={"UPLOAD_ONLY": "1"})
    assert r.returncode == 0, r.stderr + r.stdout
    aws = [line for line in calls.splitlines() if line.startswith("aws ")]
    assert aws[0].startswith("aws s3 sync") and "--exclude bundle.json" in aws[0] and "*checkpoint-*" in aws[0]
    assert aws[-1].startswith("aws s3 cp") and f"s3://{bucket}/handover/argus_prod/bundle.json" in aws[-1].split()
    assert "key=AKIAHANDOVER" in calls and "s3cret" not in r.stdout + r.stderr
    bundle = json.loads((d / "bundle.json").read_text())
    paths = {f["path"] for f in bundle["files"]}
    assert "report.json" in paths and not [p for p in paths if "checkpoint-" in p]
    # what actually reached S3 (Floci): every bundle file and bundle.json, never a checkpoint
    landed = {k.split("handover/argus_prod/", 1)[1] for k in floci.keys(bucket, "handover/argus_prod/")}
    assert landed == paths | {"bundle.json"}
    assert json.loads(floci.body(bucket, "handover/argus_prod/bundle.json")) == bundle


def test_upload_through_the_aws_cli_image_passes_an_emulator_endpoint_on_and_nothing_else(host, tmp_path):
    """Without an installed AWS CLI, upload.sh runs amazon/aws-cli in Docker: the container sees only what is passed
    to it, so AWS_ENDPOINT_URL (Floci) must be passed too, or the upload would go to real AWS. Not set: not passed."""
    repo, run = host
    make_run(repo, "argus_prod", awq=False)
    (repo / ".env").write_text("ARGUS_MODEL_BUCKET=b\nARGUS_HANDOVER_KEY_ID=k\nARGUS_HANDOVER_KEY_SECRET=s\n")
    bare = tmp_path / "no-aws-cli"                                    # the stubs, a python3, and no `aws`
    bare.mkdir()
    for f in (tmp_path / "bin").iterdir():
        if f.name != "aws":
            (bare / f.name).symlink_to(f)
    (bare / "python3").symlink_to(sys.executable)
    path = f"{bare}:/usr/bin:/bin"
    r, calls = run("hyperstack/upload.sh", "argus_prod", env={"PATH": path, "AWS_ENDPOINT_URL": "http://floci:4566"})
    assert r.returncode == 0, r.stderr
    docker = [x for x in calls.splitlines() if x.startswith("docker run") and "amazon/aws-cli" in x]
    assert len(docker) == 2 and all("-e AWS_ENDPOINT_URL=http://floci:4566" in x for x in docker)
    assert "--network" not in calls
    # the rehearsal's training VM: the emulator answers as host "aws" on its Docker network only
    (tmp_path / "calls.log").write_text("")
    r, calls = run("hyperstack/upload.sh", "argus_prod", env={
        "PATH": path, "AWS_ENDPOINT_URL": "http://aws:4566", "ARGUS_AWS_CLI_NETWORK": "argus_solution_default"})
    assert r.returncode == 0, r.stderr
    docker = [x for x in calls.splitlines() if x.startswith("docker run") and "amazon/aws-cli" in x]
    assert len(docker) == 2 and all("--network argus_solution_default" in x for x in docker)
    (tmp_path / "calls.log").write_text("")
    r, calls = run("hyperstack/upload.sh", "argus_prod", env={"PATH": path, "AWS_ENDPOINT_URL": "",
                                                                    "ARGUS_AWS_CLI_NETWORK": "argus_solution_default"})
    assert r.returncode == 0, r.stderr
    assert "amazon/aws-cli" in calls and "AWS_ENDPOINT_URL" not in calls and "--network" not in calls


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


def test_hs_handover_tries_a_failed_sync_again_and_sends_bundle_json_only_after_a_whole_one(host, monkeypatch):
    """Bug: one failed `aws s3 sync` (the rehearsal's busy Docker VM: Errno 12; on AWS a dropped connection) ended the
    hand-over, though a sync sends only what is missing. Now: tried again; bundle.json (the registrar's trigger) last."""
    repo, _ = host
    make_run(repo, "argus_t3", awq=False)
    for k, v in {"ARGUS_MODEL_BUCKET": "b", "ARGUS_HANDOVER_KEY_ID": "k", "ARGUS_HANDOVER_KEY_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    hs = load_hs(monkeypatch, repo)
    monkeypatch.setattr(hs, "aws_cli", lambda: ["aws"])
    monkeypatch.setattr(hs, "UPLOAD_RETRY_S", 0)
    calls: list[str] = []

    def fake(fails: int):
        def run(cmd, env=None):
            calls.append(cmd[2])
            return subprocess.CompletedProcess(cmd, 1 if cmd[2] == "sync" and calls.count("sync") <= fails else 0)
        return run
    monkeypatch.setattr(hs.subprocess, "run", fake(fails=1))
    hs.handover("argus_t3")
    assert calls == ["sync", "sync", "cp"]
    calls.clear()
    monkeypatch.setattr(hs.subprocess, "run", fake(fails=99))
    with pytest.raises(SystemExit, match="again to resume"):
        hs.handover("argus_t3")
    assert calls == ["sync"] * hs.UPLOAD_ATTEMPTS                  # never bundle.json after a sync that did not finish


def test_hs_aws_cli_image_gets_the_emulator_endpoint_only_when_set(monkeypatch, tmp_path):
    hs = load_hs(monkeypatch, tmp_path)
    monkeypatch.setattr(hs.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://floci:4566")
    cli = hs.aws_cli()
    assert cli[:3] == ["docker", "run", "--rm"] and "AWS_ENDPOINT_URL" in cli and "AWS_ACCESS_KEY_ID" in cli
    assert "--network" not in cli
    monkeypatch.setenv("ARGUS_AWS_CLI_NETWORK", "argus_solution_default")   # the rehearsal: Floci is host "aws" there
    cli = hs.aws_cli()
    assert cli[cli.index("--network") + 1] == "argus_solution_default"
    monkeypatch.delenv("AWS_ENDPOINT_URL")                                  # never a network without an emulator
    assert "AWS_ENDPOINT_URL" not in hs.aws_cli() and "--network" not in hs.aws_cli()


def test_upload_needs_the_handover_settings_and_a_finished_run(host):
    repo, run = host
    r, _ = run("hyperstack/upload.sh", "argus_prod")
    assert r.returncode != 0 and "no finished run" in r.stderr
    make_run(repo, "argus_prod", awq=False)
    r, _ = run("hyperstack/upload.sh", "argus_prod")
    assert r.returncode != 0 and "handover-env" in r.stderr


def test_bundle_verify_catches_a_changed_file(host):
    repo, _ = host
    d = make_run(repo, "argus_prod", awq=False)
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


def test_no_shell_script_can_rm_rf_from_an_empty_variable():
    """`rm -rf "$ROOT/$DIR"` with ROOT and DIR empty is `rm -rf /` (shellcheck SC2115, which CI runs): every
    variable that starts an rm -rf path is guarded with ${VAR:?}."""
    import re
    bad = [f"{p.relative_to(ROOT)}:{n}" for p in sorted(DEPLOY.rglob("*.sh"))
           for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
           if re.search(r'rm -rf "\$(?!\{\w+:\?\})', line)]
    assert not bad, f"guard the variable with ${{VAR:?}}: {bad}"
