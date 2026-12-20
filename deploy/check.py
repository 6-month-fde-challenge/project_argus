"""One-screen health check of this machine and the ARGUS stack on it (Windows, Linux, macOS; standard library only).

    python deploy/check.py            quick: host (GPU, disk, Docker), .env (keys present, never their values),
                                      data, images, runs, services
    python deploy/check.py --full     + CUDA inside the training image, model access for the profile, and the platform
                                      and stream test suites (their test images are removed again afterwards)

Same as: .\\argus.ps1 check [--full] (Windows), bash deploy/compose/check.sh [--full] (Linux), and the UI's
Operations -> Health check. The Hyperstack training VM has its own: python deploy/hyperstack/hs.py check [--full].
Exit code 1 when any FAIL line is printed. Nothing is written to disk and nothing is left running: every container is
started with --rm, and plain `docker run` is used instead of `docker compose run` (which leaves the compose network).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_KEYS = ("ARGUS_SCORING_TOKEN", "ARGUS_SCORING_ADMIN_TOKEN", "REDIS_PASSWORD")   # all generated when missing
IMAGES = ("argus-training", "argus-scoring", "argus-platform", "argus-frontend", "argus-stream")
TEST_IMAGES = {"platform": "argus-platform:check", "stream": "argus-stream:check"}  # removed after --full
FLOCI_NAME, FLOCI_NETWORK = "argus-test-floci", "argus-test"                      # deploy/local/test_floci.py
FLOCI_URL = f"http://{FLOCI_NAME}:4566"
PROFILE_CONFIG = {"prod": "prod_a100", "smoke": "smoke"}                              # as deploy/common.sh
PORTS = {"ARGUS_API_PORT": "8090", "ARGUS_MLFLOW_PORT": "5000", "ARGUS_SCORING_PORT": "8080",
         "ARGUS_EXPLAINER_PORT": "8000", "ARGUS_STREAM_PORT": "8003"}
COLOR = sys.stdout.isatty() and os.name != "nt" or bool(os.environ.get("WT_SESSION"))


class Report:
    def __init__(self) -> None:
        self.fails = 0

    @staticmethod
    def _line(tag: str, color: str, msg: str) -> None:
        print(f"  \033[{color}m{tag}\033[0m {msg}" if COLOR else f"  {tag} {msg}")

    def ok(self, msg: str) -> None:
        self._line("OK  ", "32", msg)

    def info(self, msg: str) -> None:
        self._line("..  ", "36", msg)

    def fail(self, msg: str) -> None:
        self.fails += 1
        self._line("FAIL", "31", msg)


def read_env(path: Path) -> dict[str, str]:
    """The .env keys (the process environment wins, as in argus.ps1 and docker compose). Values are only tested for
    presence by the callers, never printed."""
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
            if m:
                values[m.group(1)] = m.group(2).strip('"').strip("'")
    return {**values, **{k: v for k, v in os.environ.items() if k in values or k.startswith(("ARGUS_", "SCORING_"))}}


def run(cmd: list[str], env: dict | None = None, timeout: int = 1800) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                              env={**os.environ, **(env or {})})
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def get(url: str, timeout: float = 3) -> dict | None:
    """JSON (or {} for a non-JSON 200) from a local service, None when it does not answer."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read().decode(errors="replace")
        try:
            return json.loads(body)
        except ValueError:
            return {}
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------ sections
def host(rep: Report) -> bool:
    print("[host]")
    gpu = run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu", "--format=csv,noheader"])
    if gpu.returncode == 0 and gpu.stdout.strip():
        rep.ok(f"GPU: {gpu.stdout.strip().splitlines()[0]}")
    else:
        rep.fail("nvidia-smi failed (no GPU / driver)")
    free_gb = shutil.disk_usage(ROOT).free // 1024 ** 3
    (rep.ok if free_gb >= 20 else rep.fail)(f"disk free: {free_gb} GB" + ("" if free_gb >= 20 else " (keep >= 20 GB)"))
    docker = run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=60)
    if docker.returncode == 0:
        rep.ok(f"docker: {docker.stdout.strip()}")
        return True
    rep.fail("Docker is not running (start Docker Desktop; Linux: sudo systemctl start docker)")
    return False


def env_section(rep: Report, env: dict[str, str]) -> None:
    print("[.env]")
    if not (ROOT / ".env").exists():
        rep.fail(".env missing: copy .env.example .env (SETUP.md, A3)")
    for k in REQUIRED_KEYS:
        if env.get(k) and "<" not in env[k]:
            rep.ok(f"{k} set")
        else:
            rep.fail(f"{k} missing (.env): generated by .\\argus.ps1 up / serve")
    bind = env.get("ARGUS_BIND", "")
    if bind in ("", "127.0.0.1"):
        rep.ok("UI / platform / MLflow bound to 127.0.0.1")
    else:
        rep.info(f"ARGUS_BIND={bind}: the UI and platform (no login locally) listen on the network")
    scfg = env.get("SCORING_CONFIG") or "configs/prod_a100.yaml"
    if scfg.endswith("smoke.yaml"):
        rep.info(f"serving: {scfg} (the test setup: serves test runs, never production)")
    else:
        rep.ok(f"serving: {scfg} (production: candidates only)")
    hyper = "set" if env.get("HYPERSTACK_API_KEY") else "unset (needed only for Hyperstack training)"
    rep.info(f"profile: {env.get('ARGUS_PROFILE') or 'not chosen'}  HF_TOKEN {'set' if env.get('HF_TOKEN') else 'unset'}"
             f"  HYPERSTACK_API_KEY {hyper}")


def data_section(rep: Report, docker_ok: bool) -> None:
    print("[data + images]")
    kit = ROOT / "argus_sample_data" / "data" / "manifest.json"
    (rep.ok if kit.is_file() else rep.fail)("dataset argus_sample_data present" if kit.is_file()
                                            else "dataset argus_sample_data/data missing: restore it from git")
    sft = ROOT / "training" / "data" / "raw" / "training" / "sft"
    for split in ("train", "validation", "holdout"):
        n = len(list((sft / split).glob("*.jsonl.gz")))
        (rep.ok if n else rep.fail)(f"sft/{split}: {n} files" if n else f"sft/{split} missing (.\\argus.ps1 sync)")
    for table in ("features", "labels", "transactions", "customers"):
        if not (ROOT / "training" / "data" / "db" / f"{table}.parquet").exists():
            rep.fail(f"table snapshot {table}.parquet missing (.\\argus.ps1 sync)")
    if not docker_ok:
        return
    for image in IMAGES:
        # the size `docker images` shows (inspect gives the compressed size), and the age: a stale image is visible
        r = run(["docker", "image", "ls", f"{image}:latest", "--format", "{{.Size}}, built {{.CreatedSince}}"], timeout=60)
        if r.returncode == 0 and r.stdout.strip():
            rep.ok(f"image {image} ({r.stdout.strip().splitlines()[0]})")
        else:
            rep.fail(f"image {image} missing (.\\argus.ps1 build)")


def runs_section(rep: Report) -> None:
    print("[runs]")
    outputs = ROOT / "training" / "outputs"
    runs = sorted((d for d in outputs.glob("*/") if not d.name.startswith("_") and d.name != "mlruns"
                   and (d / "report.json").exists()), key=lambda d: d.stat().st_mtime, reverse=True)
    if not runs:
        rep.info("no finished run yet (.\\argus.ps1 train smoke, or Hyperstack: SETUP.md part D)")
    for d in runs:
        try:
            stages = json.loads((d / "report.json").read_text(encoding="utf-8")).get("stages", {})
        except (OSError, ValueError):
            rep.info(f"{d.name}: report.json unreadable")
            continue
        failed = [k for k, v in stages.items() if v.get("status") == "failed"]
        acc = stages.get("acceptance", {})
        verdict = f", holdout {acc.get('verdict', acc.get('status', '?'))}" if acc else ""
        rep.info(f"{d.name}: {len(stages)} stages, " + (f"FAILED at {failed[0]}" if failed else "ok") + verdict)


def training_vm_section(rep: Report) -> None:
    """A Hyperstack VM this machine created and has not deleted (hs.py keeps its state file until it deletes it).
    It bills until deleted: listed with the commands that end it. A FAIL only once it is older than a day."""
    path = ROOT / "training" / "outputs" / "_deploy" / "hyperstack_vm.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(state, dict) or not state.get("id"):
        return
    print("[training VM]")
    import time
    created = state.get("created")
    hours = (time.time() - float(created)) / 3600 if isinstance(created, (int, float)) else 0.0
    msg = (f"Hyperstack VM {state.get('name')} ({state.get('flavor') or '?'}, run {state.get('run') or '?'}) is up "
           f"{hours:.1f} h and bills until deleted: python deploy/hyperstack/hs.py status | download <run> | delete -y")
    (rep.fail if hours > 24 else rep.info)(msg)


def services_section(rep: Report, env: dict[str, str]) -> None:
    print("[services]")
    port = {k: env.get(k) or v for k, v in PORTS.items()}
    for name, url, hint in (
            ("platform", f"http://localhost:{port['ARGUS_API_PORT']}/api/v1/health", ".\\argus.ps1 up"),
            ("MLflow", f"http://localhost:{port['ARGUS_MLFLOW_PORT']}/health", ".\\argus.ps1 up")):
        (rep.ok if get(url) is not None else rep.info)(f"{name} up ({url})" if get(url) is not None
                                                      else f"{name} not running ({hint})")
    health = get(f"http://localhost:{port['ARGUS_SCORING_PORT']}/v1/health")
    if health is not None:
        rep.ok(f"Fraud Model API: {health.get('status')} | run {health.get('active_run')} | setup "
               f"{health.get('setup')} | features {(health.get('feature_store') or {}).get('backend', '?')}")
    else:
        rep.info("Fraud Model API not running (.\\argus.ps1 serve <run>)")
    for name, url, hint in (
            ("vLLM explainer", f"http://localhost:{port['ARGUS_EXPLAINER_PORT']}/health", "starts with serve"),
            ("stream", f"http://localhost:{port['ARGUS_STREAM_PORT']}/live/health", "optional: .\\argus.ps1 stream")):
        up = get(url) is not None
        (rep.ok if up else rep.info)(f"{name} up ({url})" if up else f"{name} not running ({hint})")


def full_section(rep: Report, env: dict[str, str]) -> None:
    print("[full]")
    code = [f"-v={ROOT / 'training' / d}:/workspace/{d}:ro" for d in ("argus_ft", "argus_features", "configs")]
    torch = run(["docker", "run", "--rm", "--gpus", "all", "-e", "PYTHONDONTWRITEBYTECODE=1", "argus-training:latest",
                 "python", "-c", "import torch; assert torch.cuda.is_available(); print(torch.__version__, "
                 "torch.cuda.get_device_name(0), 'bf16' if torch.cuda.is_bf16_supported() else 'no bf16')"])
    if torch.returncode == 0:
        rep.ok(f"training image sees the GPU: {torch.stdout.strip().splitlines()[-1]}")
    else:
        rep.fail("CUDA in the training image: " + (torch.stderr or torch.stdout).strip()[-300:])
    profile = env.get("ARGUS_PROFILE", "")
    if not profile:
        rep.info("no profile chosen yet (ARGUS_PROFILE): model access not checked")
    else:
        cfg = PROFILE_CONFIG.get(profile, profile)
        # HF_TOKEN reaches the container by name only (-e HF_TOKEN): its value never appears in a command line
        pf = run(["docker", "run", "--rm", "-e", "HF_TOKEN", "-e", "PYTHONDONTWRITEBYTECODE=1", *code,
                  "argus-training:latest", "python", "-m", "argus_ft.prefetch", "--config", f"configs/{cfg}.yaml",
                  "--check-only"], env={"HF_TOKEN": env.get("HF_TOKEN", "")})
        (rep.ok if pf.returncode == 0 else rep.fail)(
            f"model access for {cfg}" if pf.returncode == 0 else
            f"model access for {cfg}: " + " | ".join(l for l in pf.stdout.splitlines() if "FAIL" in l)[-400:])
    suites(rep)


def suites(rep: Report) -> None:
    """The platform and stream suites, against a throwaway Floci for their AWS tests (CLAUDE.md), as .\\argus.ps1 test
    runs them. The emulator, what it started and the test images are removed again, even on failure."""
    floci = [sys.executable, str(ROOT / "deploy" / "local" / "test_floci.py")]
    if run(["docker", "container", "inspect", FLOCI_NAME], timeout=60).returncode == 0:
        rep.info(f"test suites skipped: {FLOCI_NAME} is running (a test run in progress; it is left alone)")
        return
    try:
        up = run([*floci, "up"], timeout=600)
        if up.returncode != 0:
            rep.fail("the test AWS emulator (Floci) did not start: " + (up.stderr or up.stdout).strip()[-300:])
            return
        for suite, image in TEST_IMAGES.items():
            build = run(["docker", "build", "-q", "--build-arg", "WITH_TESTS=true", "-t", image, str(ROOT / suite)])
            if build.returncode != 0:
                rep.fail(f"{suite} test image did not build: {build.stderr.strip()[-300:]}")
                continue
            mounts = ([f"-v={ROOT / 'deploy'}:/deploy:ro", f"-v={ROOT / 'training' / 'argus_ft'}:/training/argus_ft:ro"]
                      if suite == "platform" else [])
            t = run(["docker", "run", "--rm", "--network", FLOCI_NETWORK, "-e", f"ARGUS_FLOCI_URL={FLOCI_URL}",
                     "-e", "PYTHONDONTWRITEBYTECODE=1", *mounts, image, "python", "-m", "pytest", "-q",
                     "-p", "no:cacheprovider"])
            last = (t.stdout.strip().splitlines() or ["no output"])[-1]
            (rep.ok if t.returncode == 0 else rep.fail)(f"{suite} tests: {last}")
    finally:                                                          # leave nothing behind
        run([*floci, "down"], timeout=600)
        run(["docker", "rmi", "-f", *TEST_IMAGES.values()], timeout=300)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    unknown = [a for a in args if a != "--full"]
    if unknown:
        print(f"unknown argument(s): {' '.join(unknown)}\nusage: python deploy/check.py [--full]", file=sys.stderr)
        return 2
    import platform
    import time
    print(f"ARGUS check  ({platform.node()}, {time.strftime('%Y-%m-%d %H:%M:%S')}, {ROOT})")
    rep, env = Report(), read_env(ROOT / ".env")
    docker_ok = host(rep)
    env_section(rep, env)
    data_section(rep, docker_ok)
    runs_section(rep)
    training_vm_section(rep)
    services_section(rep, env)
    if "--full" in args:
        if docker_ok:
            full_section(rep, env)
        else:
            rep.fail("--full needs Docker")
    print()
    if rep.fails:
        print(f"{rep.fails} problem(s): fix the FAIL lines above")
        return 1
    print("ALL GOOD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
