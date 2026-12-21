#!/usr/bin/env python3
"""Train on Hyperstack from your machine (Windows, Linux, macOS; standard library + ssh). Plan D: the Hyperstack VM
only trains. It is created through the Hyperstack API for a run and deleted when the run is safe elsewhere.

    python deploy/hyperstack/hs.py pipeline --profile prod   # the whole thing, unattended:
                                  create VM -> copy code + training settings -> setup -> train -> upload the bundle to
                                  the AWS hand-over (if set) -> download a laptop copy -> delete the VM
                                  [--flavor n3-A100x2] [--resume] [-- --set pilot.max_steps=30 ...]
                                  --profile: prod, smoke or any profile of training/configs (not base)
                                  --resume: continue this machine's copy of a failed run from its first unfinished stage
    python deploy/hyperstack/hs.py create                    # a VM (API), SSH open to this machine's IP only
    python deploy/hyperstack/hs.py status | list             # the VM this machine created | every ARGUS VM
    python deploy/hyperstack/hs.py list --flavors | --images # the machine sizes / OS images of HYPERSTACK_REGION
    python deploy/hyperstack/hs.py push                      # code + the training settings of .env to the VM
    python deploy/hyperstack/hs.py setup --profile prod      # setup_vm.sh on the VM (Docker, image, data, models)
    python deploy/hyperstack/hs.py check [--full]            # check.sh on the VM
    python deploy/hyperstack/hs.py train --profile prod [--wait] [--resume] [-- --set pilot.max_steps=30]
    python deploy/hyperstack/hs.py logs                      # the VM's training log (follows it)
    python deploy/hyperstack/hs.py upload <run>              # on the VM: the run's bundle -> S3 hand-over (upload-only)
    python deploy/hyperstack/hs.py download <run>            # the run's bundle -> training/outputs/<run> on this machine
                                  (--replace: replace a local copy of the same name; never mixed)
    python deploy/hyperstack/hs.py handover <run>            # this machine's copy -> S3 hand-over (no VM needed)
    python deploy/hyperstack/hs.py ssh [command]             # a shell on the VM (or one command)
    python deploy/hyperstack/hs.py delete [-y]               # delete the VM (billing stops)
Same as: bash deploy/hyperstack/vm.sh | pipeline.sh | bundle.sh, and the UI's Operations page (group Hyperstack).

Settings (environment, else .env next to docker-compose.yml):
  HYPERSTACK_API_KEY          required (Hyperstack console -> API keys)
  HYPERSTACK_REGION           CANADA-1        HYPERSTACK_FLAVOR  n3-A100x1,n3-H100x1,n3-L40x1 (the first in stock)
  HYPERSTACK_IMAGE            Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker   (`list --images` shows the choices)
  HYPERSTACK_ENVIRONMENT      argus           HYPERSTACK_KEYPAIR argus-operator
  HYPERSTACK_SSH_KEY          ~/.ssh/id_ed25519 (its .pub is registered as the key pair)
  HYPERSTACK_MAX_HOURS        overrun guard of `pipeline` (prod 30, smoke 3)
  HF_TOKEN                    copied to the VM's .env (optional; nothing else of your .env is)
  ARGUS_MODEL_BUCKET, ARGUS_HANDOVER_KEY_ID, ARGUS_HANDOVER_KEY_SECRET   the AWS hand-over (`python deploy/ops.py
                              handover-env --write` puts them in .env); unset: the run is only downloaded to this machine
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]                                  # argus_solution/
sys.path.insert(0, str(HERE))
from bundle import EXCLUDE, build as build_bundle, code_tar  # noqa: E402
from hyperstack_api import Hyperstack, HyperstackError, vm_name  # noqa: E402

STATE = ROOT / "training" / "outputs" / "_deploy" / "hyperstack_vm.json"
REMOTE_DIR = "argus_solution"
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
# what the VM gets from this machine's .env: training only (never the scoring tokens or AWS credentials)
VM_ENV_KEYS = ("HF_TOKEN", "ARGUS_MODEL_BUCKET", "ARGUS_HANDOVER_KEY_ID", "ARGUS_HANDOVER_KEY_SECRET", "AWS_REGION",
               "PIP_INDEX_URL")
# what the VM needs to train: the compose file, the training package, the shared deploy scripts and the dataset
PUSH = ("docker-compose.yml", "training", "deploy/common.sh", "deploy/hyperstack", "argus_sample_data/data")
MAX_HOURS = {"prod": 30, "smoke": 3}    # any other profile: 30
PROFILES = ("prod", "smoke")             # prod = configs/prod.yaml, smoke = the test profile, or any other
PROFILE_CONFIG = {"prod": "prod", "smoke": "smoke"}   # profile of training/configs (deploy/common.sh)
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
FLAVOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,62}(,[A-Za-z0-9][A-Za-z0-9._-]{1,62}){0,5}$")  # n3-A100x1, or a preference list
# The machine when none is chosen: the first of these in stock (the prod profile sizes its batches for the GPU it gets)
DEFAULT_FLAVORS = "n3-A100x1,n3-H100x1,n3-L40x1"
LAPTOP_PREFIX = "argus-laptop"           # VM names: argus-laptop-<run> (AWS retrain VMs are argus-train-<run>)
DONE = re.compile(r"\[train\.sh\] finished with exit code (\d+)")
# SSH calls that must not hang the pipeline (a connection that stops answering without closing kept `follow` waiting
# for hours while the VM billed): a short query gets SSH_QUERY_TIMEOUT_S, the code + dataset upload PUSH_TIMEOUT_S.
SSH_QUERY_TIMEOUT_S = 120
PUSH_TIMEOUT_S = 1800
SSH_TIMED_OUT = 124                      # rsh's return code when the call was stopped at its timeout


def log(msg: str) -> None:
    print(f"\n\033[1;34m==> {msg}\033[0m", flush=True)


def load_env() -> None:
    """KEY=VALUE lines of .env without overriding the environment (last value of a repeated key wins)."""
    path = ROOT / ".env"
    if not path.exists():
        return
    raw = path.read_bytes()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", errors="replace")
    values = {}
    for line in text.replace("﻿", "").splitlines():
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if m:
            values[m.group(1)] = m.group(2).strip('"').strip("'")
    for k, v in values.items():
        os.environ.setdefault(k, v)


def setting(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


def profile_arg(value: str) -> str:
    """prod, smoke, or the name of another profile in training/configs (the VM gets the same folder; not base)."""
    if value in PROFILES:
        return value
    if (PROFILE_RE.match(value) and value != "base"
            and (ROOT / "training" / "configs" / f"{value}.yaml").is_file()):
        return value
    raise argparse.ArgumentTypeError(f"'{value}': prod, smoke or a profile in training/configs (not base)")


def set_items(args: list[str]) -> list[str]:
    """The key=value of every --set in the trainer's arguments (--set=k=v or --set k=v)."""
    out, it = [], iter(args)
    for a in it:
        if a.startswith("--set="):
            out.append(a[len("--set="):])
        elif a == "--set":
            out.append(next(it, ""))
    return out


def _profile_doc(path: Path) -> dict:
    """A profile with its `extends:` chain merged, as argus_ft.config reads it."""
    import yaml  # PyYAML: installed with the AWS CLI v1 (pip); optional for everything else in this tool
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    parent = raw.pop("extends", None)
    if not parent:
        return raw
    def merge(base: dict, over: dict) -> dict:
        out = dict(base)
        for k, v in over.items():
            out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
        return out
    return merge(_profile_doc(path.parent / parent), raw)


def override_problem(profile: str, args: list[str]) -> str:
    """'' when every --set key is a setting of the profile the run trains, else what is wrong. Checked before a VM
    exists: the trainer ignores a key it does not read, so a typo would bill hours with the default value (the same
    rule as the Operations page and the AWS console: platform ProfileRepository.check_run_overrides)."""
    items = [i.strip() for i in set_items(args)]
    if not items:
        return ""
    bad = [i for i in items if "=" not in i or not i.split("=", 1)[0].strip()]
    if bad:
        return f"override {bad[0]!r}: key=value expected"
    name = profile
    try:
        doc = _profile_doc(ROOT / "training" / "configs" / f"{name}.yaml")
    except ImportError:
        print("note: PyYAML is not installed here (pip install pyyaml), so the override keys are not checked")
        return ""
    for item in items:
        node = doc
        for part in item.split("=", 1)[0].strip().split("."):
            if not isinstance(node, dict) or part not in node:
                return (f"override {item!r}: '{part}' is not a setting of profile '{name}' (a typo? add a new "
                        "setting to a profile first)")
            node = node[part]
        if isinstance(node, dict):
            return f"override {item!r}: a whole section cannot be replaced, set its keys one by one"
    return ""


def flavor_arg(value: str) -> str:
    if not FLAVOR_RE.match(value):
        raise argparse.ArgumentTypeError(f"'{value}': a Hyperstack flavor name such as n3-A100x1, or several in order "
                                         "of preference: n3-A100x1,n3-L40x1")
    return value


def pick_flavor(hs, region: str, wanted: str) -> str:
    """One flavor name: `wanted` itself, or the first of a comma-separated preference list that the region has in
    stock (a sold-out A100 then falls back to the next GPU instead of failing; training sizes its batches for the GPU
    it gets: training/configs/gpu)."""
    names = [n.strip() for n in wanted.split(",") if n.strip()]
    if len(names) == 1:
        return names[0]
    stock = {f["name"]: f.get("stock_available") for f in hs.flavors(region)}
    for name in names:
        if stock.get(name):
            if name != names[0]:
                log(f"{', '.join(names[:names.index(name)])} not in stock in {region}: using {name}")
            return name
    sys.exit(f"none of {', '.join(names)} is in stock in {region} (hs.py list --flavors): try later, another region "
             "(HYPERSTACK_REGION) or other flavors")


def api() -> Hyperstack:
    return Hyperstack(setting("HYPERSTACK_API_KEY"))


def ssh_key() -> Path:
    return Path(os.path.expanduser(setting("HYPERSTACK_SSH_KEY", "~/.ssh/id_ed25519")))


def my_ip() -> str:
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as r:
        return r.read().decode().strip()


# ------------------------------------------------------------------ the VM this machine created
def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1))


def current() -> dict:
    s = load_state()
    if not s.get("id"):
        sys.exit("no VM recorded (training/outputs/_deploy/hyperstack_vm.json): python deploy/hyperstack/hs.py create")
    return s


def ssh_base(ip: str) -> list[str]:
    return ["ssh", "-i", str(ssh_key()), "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=6", "-o", f"UserKnownHostsFile={ROOT / 'training' / 'outputs' / '_deploy' / 'known_hosts'}",
            f"{setting('HYPERSTACK_SSH_USER', 'ubuntu')}@{ip}"]


def rsh(command: str, check: bool = True, capture: bool = False, input_: bytes | None = None,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    """Run a command on the VM. With `timeout` (seconds) the SSH process is stopped when it has not finished by then:
    the call returns SSH_TIMED_OUT (or, with check, stops the command) instead of waiting forever on a dead link."""
    s = current()
    try:
        r = subprocess.run(ssh_base(s["ip"]) + [command], input=input_, capture_output=capture, timeout=timeout)
    except subprocess.TimeoutExpired:          # subprocess.run has already killed the ssh process
        if check:
            sys.exit(f"on the VM, no answer within {timeout:.0f} s: {command[:120]}")
        return subprocess.CompletedProcess(command, SSH_TIMED_OUT, b"" if capture else None, b"" if capture else None)
    if check and r.returncode != 0:
        sys.exit(f"on the VM, failed ({r.returncode}): {command[:120]}")
    return r


def wait_ssh(ip: str, minutes: float = 10) -> None:
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        r = subprocess.run(ssh_base(ip)[:-1] + ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_base(ip)[-1], "true"],
                           capture_output=True)
        if r.returncode == 0:
            return
        time.sleep(15)
    sys.exit(f"SSH to {ip} did not answer within {minutes:.0f} min")


# ------------------------------------------------------------------ commands
def create(profile: str = "prod", run: str = "", flavor: str = "", keep: bool = False) -> dict:
    if load_state().get("id"):
        s = load_state()
        if api().vm(s["id"]):
            print(f"VM {s['name']} ({s['ip']}) exists already: python deploy/hyperstack/hs.py delete first")
            return s
    key = ssh_key()
    if not key.with_suffix(key.suffix + ".pub").exists():
        sys.exit(f"{key}.pub not found: ssh-keygen -t ed25519 -f {key}   (or set HYPERSTACK_SSH_KEY)")
    hs = api()
    env, region = setting("HYPERSTACK_ENVIRONMENT", "argus"), setting("HYPERSTACK_REGION", "CANADA-1")
    wanted = flavor or setting("HYPERSTACK_FLAVOR", DEFAULT_FLAVORS)
    image = setting("HYPERSTACK_IMAGE", "Ubuntu Server 22.04 LTS R550 CUDA 12.4 with Docker")
    keypair = setting("HYPERSTACK_KEYPAIR", "argus-operator")
    log(f"Hyperstack: environment {env} ({region}), key pair {keypair}")
    hs.ensure_environment(env, region)
    hs.ensure_keypair(keypair, env, key.with_suffix(key.suffix + ".pub").read_text())
    images = hs.image_names(region)
    if images and image not in images:
        sys.exit(f"image '{image}' is not offered in {region}. Set HYPERSTACK_IMAGE to one of:\n  " + "\n  ".join(images))
    # argus-laptop-*: driven from this machine, which deletes it. The AWS reaper (when AWS is up) deletes one only if
    # this machine stopped looking after it: its run reached S3 (or failed) more than a grace period ago, so a laptop
    # that shut down mid-run cannot leave it billing. A run saved nowhere is never deleted (past the time limit the
    # reaper e-mails instead), nor a VM kept with --keep-vm (terraform/modules/functions/src/retrain.py)
    flavor = pick_flavor(hs, region, wanted)   # last: every other check passed before the stock is asked
    run = run or local_run_name(profile)
    name = vm_name(LAPTOP_PREFIX, run or f"{profile}_{time.strftime('%Y%m%d%H%M')}")
    log(f"Create VM {name}: {flavor}, {image}")
    labels = (["argus", f"profile={profile}", f"flavor={flavor}"] + ([f"run={run}"] if run else [])
              + (["keep=1"] if keep else []))   # keep=1 (--keep-vm): the reaper never deletes it
    vm = hs.create_vm(name, env, flavor, image, keypair, labels=labels)
    state = {"id": vm["id"], "name": name, "ip": "", "profile": profile, "run": run, "flavor": flavor,
             "created": time.time()}
    save_state(state)   # recorded before waiting: `delete` works even if the wait fails
    vm = hs.wait_active(vm["id"])
    state["ip"] = vm["floating_ip"]
    save_state(state)
    ip = my_ip()
    hs.allow_ssh(vm["id"], f"{ip}/32")
    print(f"  SSH open to {ip}/32 only")
    wait_ssh(state["ip"])
    print(f"  VM {name} ready: {state['ip']} (billing until `python deploy/hyperstack/hs.py delete`)")
    return state


def status() -> None:
    s = load_state()
    if not s.get("id"):
        print("no VM recorded on this machine")
        return
    vm = api().vm(s["id"])
    if not vm:
        print(f"VM {s['name']} no longer exists (deleted)")
        return
    hours = (time.time() - s.get("created", time.time())) / 3600
    print(f"VM {s['name']} id {s['id']} {vm.get('status')} ip {vm.get('floating_ip')} flavor "
          f"{(vm.get('flavor') or {}).get('name', '?')}  up {hours:.1f} h")


def list_vms(images: bool = False, flavors: bool = False) -> None:
    hs = api()
    if images:
        print("\n".join(hs.image_names(setting("HYPERSTACK_REGION", "CANADA-1"))))
        return
    if flavors:   # the machine sizes --flavor / HYPERSTACK_FLAVOR accept here (stock: what can be created now)
        rows = hs.flavors(setting("HYPERSTACK_REGION", "CANADA-1"))
        print("\n".join(f"{f['name']:<22} {f['gpu_count']} x {f['gpu']:<14} {f['cpu']} vCPU {f['ram']} GB RAM  "
                        f"{'in stock' if f.get('stock_available') else 'no stock now'}" for f in rows)
              or "no GPU flavors listed for this region")
        return
    vms = hs.vms(LAPTOP_PREFIX) + hs.vms("argus-train")     # this machine's kind, and the AWS retrain Lambda's
    print("\n".join(f"{v.get('id')}  {v.get('name')}  {v.get('status')}  {v.get('floating_ip')}" for v in vms)
          or "no ARGUS training VM")


def push() -> None:
    log("Code, dataset + training settings -> the VM")
    rsh(f"mkdir -p ~/{REMOTE_DIR} && tar xzf - -C ~/{REMOTE_DIR}", input_=code_tar(ROOT, PUSH), timeout=PUSH_TIMEOUT_S)
    lines = [f"{k}={os.environ[k]}" for k in VM_ENV_KEYS if os.environ.get(k)]
    # merged into the VM's .env (its own values, e.g. ARGUS_PROFILE, stay); never printed
    script = ("umask 077; cd ~/{d}; touch .env; f=$(mktemp); cat > \"$f\"; "
              "while IFS= read -r l; do k=${{l%%=*}}; grep -v \"^$k=\" .env > .env.tmp || true; mv .env.tmp .env; "
              "echo \"$l\" >> .env; done < \"$f\"; rm -f \"$f\"; chmod 600 .env").format(d=REMOTE_DIR)
    if lines:  # none at all is fine: the dataset travels with the code, HF_TOKEN is optional
        rsh(script, input_=("\n".join(lines) + "\n").encode(), timeout=SSH_QUERY_TIMEOUT_S)
    print(f"  code, dataset and {len(lines)} training settings copied (the VM never gets the scoring tokens or AWS "
          "credentials)")


def setup(profile: str) -> None:
    log(f"setup_vm.sh (profile {profile})")
    rsh(f"cd ~/{REMOTE_DIR} && PROFILE={shlex.quote(profile)} bash deploy/hyperstack/setup_vm.sh")


def check(full: bool = False) -> int:
    return rsh(f"cd ~/{REMOTE_DIR} && bash deploy/hyperstack/check.sh{' --full' if full else ''}", check=False).returncode


def train(profile: str, args: list[str], run: str = "", wait: bool = False, max_hours: float = 0,
          upload: bool = True, resume: bool = False) -> int:
    if why := override_problem(profile, args):
        print(f"NOT STARTED: {why}")
        return 1
    env = (f"PROFILE={shlex.quote(profile)}" + (f" RUN_NAME={shlex.quote(run)}" if run else "")
           + ("" if upload else " NO_UPLOAD=1") + (" RESUME=1" if resume else ""))
    log(f"train.sh ({profile}{', run ' + run if run else ''})")
    rsh(f"cd ~/{REMOTE_DIR} && {env} bash deploy/hyperstack/train.sh {' '.join(shlex.quote(a) for a in args)}")
    return follow(max_hours or MAX_HOURS.get(profile, 30)) if wait else 0


def follow(max_hours: float) -> int:
    """Print the VM's training log as it grows, until train.sh's last line (-> its exit code) or the overrun guard."""
    start, seen = time.time(), 0
    path = f"~/{REMOTE_DIR}/training/outputs/_logs/train.log"
    while True:
        r = rsh(f"tail -n +{seen + 1} {path} 2>/dev/null", check=False, capture=True, timeout=SSH_QUERY_TIMEOUT_S)
        if r.returncode == SSH_TIMED_OUT:
            print(f"  (SSH did not answer within {SSH_QUERY_TIMEOUT_S} s; the run continues on the VM in tmux - retrying)")
        elif r.returncode == 0 and r.stdout:
            text = r.stdout.decode(errors="replace")
            sys.stdout.write(text)
            sys.stdout.flush()
            seen += text.count("\n")
            m = DONE.search(text)
            if m:
                return int(m.group(1))
        elif r.returncode == 255:
            print("  (SSH dropped; the run continues on the VM in tmux - retrying)")
        if time.time() - start > max_hours * 3600:
            print(f"\nOVERRUN: still training after {max_hours} h (HYPERSTACK_MAX_HOURS)")
            return 124
        time.sleep(60)


def _run_on_vm(run: str, attempts: int = 3) -> bool:
    """Does training/outputs/<run>/report.json exist on the VM? Only a clear "no" (test exits 1) is False: a call that
    times out or drops (SSH 255) is tried again, and if the VM never answers the run is assumed to be there, so the
    pipeline keeps the VM instead of deleting the only copy of a finished run."""
    for attempt in range(1, attempts + 1):
        r = rsh(f"test -f ~/{REMOTE_DIR}/training/outputs/{run}/report.json", check=False, timeout=SSH_QUERY_TIMEOUT_S)
        if r.returncode in (0, 1):
            return r.returncode == 0
        print(f"  (no clear answer from the VM about training/outputs/{run}: attempt {attempt} of {attempts})")
    return True


def upload(run: str) -> None:
    log(f"VM -> S3 hand-over: {run}")
    rsh(f"cd ~/{REMOTE_DIR} && UPLOAD_ONLY=1 bash deploy/hyperstack/train.sh {shlex.quote(run)}")


def local_run_name(profile: str, run: str = "") -> str:
    """The run name a profile trains under (its config's run_name, following `extends:`), or the given one."""
    if run:
        return run
    cfg, seen = ROOT / "training" / "configs" / f"{PROFILE_CONFIG.get(profile, profile)}.yaml", set()
    while cfg.exists() and cfg not in seen:
        seen.add(cfg)
        text = cfg.read_text(encoding="utf-8")
        m = re.search(r"^run_name:\s*([A-Za-z0-9_-]+)", text, re.M)
        if m:
            return m.group(1)
        ext = re.search(r"^extends:\s*(\S+)", text, re.M)
        if not ext:
            break
        cfg = cfg.parent / ext.group(1)
    return ""


def local_clash(run: str) -> str | None:
    """Why training/outputs/<run> on this machine must not be written into, or None. Unpacking a run over another
    of the same name would mix their files (a scorer of the old run next to the report of the new one)."""
    if run and (ROOT / "training" / "outputs" / run).exists():
        return (f"training/outputs/{run} already exists on this machine (an earlier run of the same name). It is not "
                "overwritten, because the files of the two runs would mix. Rename or delete that folder, train under "
                "another name (--run-name), or pass --replace (the local copy is replaced as a whole).")
    return None


def download(run: str, replace: bool = False) -> Path:
    """The run's bundle (checkpoints and optimizer states left behind) -> training/outputs/<run> on this machine.
    It is unpacked into training/outputs/_download_<run>, checked against bundle.json and only then moved into place:
    an interrupted or bad download never touches the folder, and --replace swaps the old folder out as a whole."""
    if not RUN_RE.match(run):
        sys.exit(f"not a run name: {run}")
    outputs = ROOT / "training" / "outputs"
    final, tmp, old = outputs / run, outputs / f"_download_{run}", outputs / f"_replaced_{run}"
    if not replace and (why := local_clash(run)):
        sys.exit(why)
    log(f"VM -> this machine: training/outputs/{run}")
    excludes = " ".join(f"--exclude={shlex.quote(p)}" for p in EXCLUDE if p != "bundle.json")
    cmd = (f"cd ~/{REMOTE_DIR}/training/outputs && test -f {run}/report.json && "
           f"(python3 ~/{REMOTE_DIR}/deploy/hyperstack/bundle.py {run} >&2) && tar czf - {excludes} {run}")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        proc = subprocess.Popen(ssh_base(current()["ip"]) + [cmd], stdout=subprocess.PIPE)
        with tarfile.open(fileobj=proc.stdout, mode="r|gz") as tar:
            tar.extractall(tmp, filter="data")
        if proc.wait() != 0:
            sys.exit(f"download of {run} failed (does training/outputs/{run}/report.json exist on the VM?)")
        sys.path.insert(0, str(HERE))
        from bundle import verify
        bad = verify(tmp / run)
        if bad:
            sys.exit(f"the downloaded copy does not match its bundle.json: {bad[:5]}")
        if final.exists():                       # --replace: the old folder goes as a whole, nothing of it survives
            shutil.rmtree(old, ignore_errors=True)
            final.rename(old)
        (tmp / run).rename(final)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"  training/outputs/{run}: every file matches bundle.json (sha256)")
    return final


def push_run(run: str) -> None:
    """This machine's copy of a run (a failed run's finished stages, downloaded when it failed) -> the VM's
    training/outputs/<run>, streamed (no copy in memory or on disk), then checked there against its bundle.json."""
    run_dir = ROOT / "training" / "outputs" / run
    if not (run_dir / "report.json").is_file():
        sys.exit(f"nothing to resume: training/outputs/{run}/report.json is missing on this machine")
    log(f"this machine -> VM: training/outputs/{run} (the finished stages)")
    cmd = (f"rm -rf ~/{REMOTE_DIR}/training/outputs/{run} && mkdir -p ~/{REMOTE_DIR}/training/outputs && "
           f"tar xf - -C ~/{REMOTE_DIR}/training/outputs")
    proc = subprocess.Popen(ssh_base(current()["ip"]) + [cmd], stdin=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|") as tar:
            tar.add(run_dir, arcname=run, filter=lambda ti: None if excluded_member(ti.name, run) else ti)
    finally:
        proc.stdin.close()
    if proc.wait() != 0:
        sys.exit(f"copying training/outputs/{run} to the VM failed")
    if (run_dir / "bundle.json").is_file():
        rsh(f"cd ~/{REMOTE_DIR} && python3 deploy/hyperstack/bundle.py training/outputs/{shlex.quote(run)} --verify")
    print(f"  training/outputs/{run} is on the VM")


def excluded_member(name: str, run: str) -> bool:
    """bundle.py EXCLUDE for a tar member <run>/<path> (checkpoints and optimizer states never travel)."""
    from bundle import excluded
    rel = name[len(run) + 1:] if name.startswith(run + "/") else ""
    return bool(rel) and excluded(rel) and not rel.endswith("bundle.json")


UPLOAD_ATTEMPTS, UPLOAD_RETRY_S = 3, 10   # hand-over: tries of each upload command, and the pause between them


def aws_cli() -> list[str]:
    if shutil.which("aws"):
        return ["aws"]
    if shutil.which("docker"):
        # AWS_ENDPOINT_URL only when set (an emulator such as Floci; never on AWS): the container sees nothing else
        endpoint = ["-e", "AWS_ENDPOINT_URL"] if os.environ.get("AWS_ENDPOINT_URL") else []
        # the emulator's Docker network (the local rehearsal: Floci answers as host "aws" there), never on AWS
        if endpoint and os.environ.get("ARGUS_AWS_CLI_NETWORK"):
            endpoint += ["--network", os.environ["ARGUS_AWS_CLI_NETWORK"]]
        return ["docker", "run", "--rm", "-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY", "-e", "AWS_REGION",
                *endpoint, "-v", f"{ROOT / 'training' / 'outputs'}:/outputs:ro", "amazon/aws-cli:2.27.50"]
    sys.exit("neither the AWS CLI nor Docker is available for the upload")


def handover(run: str) -> None:
    """This machine's copy -> s3://<bucket>/handover/<run>/ with the upload-only key (bundle.json last)."""
    run_dir = ROOT / "training" / "outputs" / run
    if not (run_dir / "report.json").is_file():
        sys.exit(f"no finished run training/outputs/{run}")
    bucket, key_id, secret = (setting("ARGUS_MODEL_BUCKET"), setting("ARGUS_HANDOVER_KEY_ID"),
                              setting("ARGUS_HANDOVER_KEY_SECRET"))
    if not (bucket and key_id and secret):
        sys.exit("ARGUS_MODEL_BUCKET / ARGUS_HANDOVER_KEY_ID / ARGUS_HANDOVER_KEY_SECRET are not set "
                 "(python deploy/ops.py handover-env --write puts them in .env)")
    m = build_bundle(run_dir)
    print(f"  bundle.json: status {m['status']}, {len(m['files'])} files")
    cli = aws_cli()
    src = str(run_dir) if cli == ["aws"] else f"/outputs/{run}"
    env = {**os.environ, "AWS_ACCESS_KEY_ID": key_id, "AWS_SECRET_ACCESS_KEY": secret,
           "AWS_REGION": setting("AWS_REGION", "ap-south-1")}
    env.pop("AWS_SESSION_TOKEN", None)
    env.pop("AWS_PROFILE", None)
    dest = f"s3://{bucket}/handover/{run}"
    log(f"this machine -> {dest}/")
    excl = [x for p in EXCLUDE for x in ("--exclude", p)]
    # a sync sends only what is missing, so a failed one (a dropped connection, a busy machine) is tried again; bundle.json
    # goes last and only after a whole sync: its S3 event starts the registrar
    for cmd in (cli + ["s3", "sync", src, f"{dest}/", "--only-show-errors", "--no-progress", *excl],
                cli + ["s3", "cp", f"{src}/bundle.json", f"{dest}/bundle.json", "--only-show-errors", "--no-progress"]):
        for attempt in range(1, UPLOAD_ATTEMPTS + 1):
            if subprocess.run(cmd, env=env).returncode == 0:
                break
            if attempt == UPLOAD_ATTEMPTS:
                sys.exit(f"upload failed ({UPLOAD_ATTEMPTS} attempts): run `hs.py handover {run}` again to resume it")
            print(f"  upload attempt {attempt} of {UPLOAD_ATTEMPTS} failed: trying again (only what is missing)")
            time.sleep(UPLOAD_RETRY_S)
    print("  uploaded (bundle.json last): the registrar checks the checksums and registers the run in MLflow")


def delete(yes: bool = False) -> None:
    s = load_state()
    if not s.get("id"):
        print("no VM recorded on this machine")
        return
    if not yes and input(f"Delete VM {s['name']} ({s.get('ip')})? Everything on it is lost. Type its name: ").strip() != s["name"]:
        sys.exit("aborted")
    gone = api().delete_vm(s["id"])
    STATE.unlink(missing_ok=True)
    print(f"VM {s['name']} {'deleted' if gone else 'was already gone'}: billing stopped")


def pipeline(profile: str, args: list[str], run: str = "", keep_vm: bool = False, skip_download: bool = False,
             replace: bool = False, flavor: str = "", resume: bool = False) -> int:
    """create -> push -> setup -> train (wait) -> upload (train.sh, when the hand-over is set) -> download -> delete.
    The VM is deleted on every exit unless --keep-vm / KEEP_VM=1 - except when a finished run exists ONLY on the VM
    (neither uploaded nor downloaded): deleting would destroy it, so the VM is kept and you are told.
    A run that fails half way is downloaded too (its finished stages); --resume continues it on a new VM: this
    machine's training/outputs/<run> goes to the VM, the ladder starts at its first unfinished stage, and the
    finished run replaces the local copy."""
    t0 = time.time()
    run = run or ""
    if why := override_problem(profile, args):
        print(f"PIPELINE NOT STARTED: {why}")
        return 1
    if resume:
        run = local_run_name(profile, run)
        if not (ROOT / "training" / "outputs" / run / "report.json").is_file():
            print(f"PIPELINE NOT STARTED: nothing to resume in training/outputs/{run} (no report.json on this machine)")
            return 1
        replace = True                       # the resumed run replaces its partial copy here, as a whole
    # checked before a VM exists (it costs nothing yet): the laptop copy at the end must not land on another run
    if not skip_download and not replace and (why := local_clash(local_run_name(profile, run))):
        print(f"PIPELINE NOT STARTED: {why} To continue a failed run from its first unfinished stage, add --resume.")
        return 1
    stage, trained, safe, code = "create", False, False, 1
    try:
        state = create(profile, run, flavor, keep=keep_vm or os.environ.get("KEEP_VM") == "1")
        stage = "push"
        push()
        if resume:
            stage = "push the run"
            push_run(run)
        stage = "setup"
        setup(profile)
        stage = "train"
        handover_set = all(setting(k) for k in ("ARGUS_MODEL_BUCKET", "ARGUS_HANDOVER_KEY_ID", "ARGUS_HANDOVER_KEY_SECRET"))
        code = train(profile, args, run=run, wait=True, resume=resume,
                     max_hours=float(setting("HYPERSTACK_MAX_HOURS") or MAX_HOURS.get(profile, 30)))
        out_run = run or rsh(f"cd ~/{REMOTE_DIR} && bash -c 'source deploy/common.sh >/dev/null; "
                             f"run_for_profile {shlex.quote(profile)}'", capture=True,
                             timeout=SSH_QUERY_TIMEOUT_S).stdout.decode().strip()
        trained = _run_on_vm(out_run)
        safe = trained and handover_set and code == 0       # train.sh uploaded it (exit code includes the upload)
        if trained and not skip_download:
            stage = "download"
            download(out_run, replace=replace)
            safe = True
        print(f"\nPIPELINE {'DONE' if code == 0 else 'FINISHED WITH ERRORS'} in {(time.time() - t0) / 3600:.1f} h: "
              f"run {out_run}" + (", uploaded to the AWS hand-over" if handover_set and code == 0 else "")
              + ("" if skip_download else f", laptop copy in training/outputs/{out_run}"))
        if code != 0 and trained and not skip_download:
            print(f"  its finished stages are kept: continue it on a new VM with\n    python deploy/hyperstack/hs.py "
                  f"pipeline --profile {profile} --run-name {out_run} --resume   (UI: Train on Hyperstack, tick resume)")
        return code
    except (SystemExit, HyperstackError, KeyboardInterrupt) as e:
        print(f"\nPIPELINE FAILED at {stage}: {e}")
        return 1
    finally:
        if keep_vm or os.environ.get("KEEP_VM") == "1":
            print("VM kept (--keep-vm): delete it with python deploy/hyperstack/hs.py delete -y")
        elif trained and not safe:
            print("\033[31mVM KEPT: the finished run exists only on the VM (not uploaded, not downloaded). Copy it "
                  "(hs.py download <run> / hs.py upload <run>), then hs.py delete -y. The VM bills until then.\033[0m")
        elif load_state().get("id"):
            try:
                delete(yes=True)
            except (SystemExit, HyperstackError) as e:
                print(f"\033[31mcould not delete the VM ({e}): delete it in the Hyperstack console\033[0m")


def main(argv=None) -> None:
    load_env()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("pipeline")
    s.add_argument("--profile", required=True, type=profile_arg, help="prod, smoke or another profile")
    s.add_argument("--run-name", default="")
    s.add_argument("--flavor", default="", type=lambda v: flavor_arg(v) if v else "",
                   help="Hyperstack flavor, or several in order of preference (the first in stock is used); default HYPERSTACK_FLAVOR, else " + DEFAULT_FLAVORS)
    s.add_argument("--resume", action="store_true",
                   help="continue training/outputs/<run> of this machine from its first unfinished stage")
    s.add_argument("--keep-vm", action="store_true")
    s.add_argument("--no-download", action="store_true", help="the AWS hand-over only (no laptop copy)")
    s.add_argument("--replace", action="store_true", help="replace a local training/outputs/<run> of the same name")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s = sub.add_parser("create")
    s.add_argument("--profile", default="prod", type=profile_arg)
    s.add_argument("--flavor", default="", type=lambda v: flavor_arg(v) if v else "")
    sub.add_parser("status")
    s = sub.add_parser("list")
    s.add_argument("--images", action="store_true")
    s.add_argument("--flavors", action="store_true", help="the GPU machine sizes of HYPERSTACK_REGION")
    sub.add_parser("push")
    s = sub.add_parser("setup")
    s.add_argument("--profile", required=True, type=profile_arg)
    s = sub.add_parser("check")
    s.add_argument("--full", action="store_true")
    s = sub.add_parser("train")
    s.add_argument("--profile", required=True, type=profile_arg)
    s.add_argument("--run-name", default="")
    s.add_argument("--wait", action="store_true")
    s.add_argument("--no-upload", action="store_true")
    s.add_argument("--resume", action="store_true", help="continue the VM's training/outputs/<run> (RESUME=1 train.sh)")
    s.add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("logs")
    for name in ("upload", "download", "handover"):
        s = sub.add_parser(name)
        s.add_argument("run")
        if name == "download":
            s.add_argument("--replace", action="store_true", help="replace a local copy of the same name as a whole")
    s = sub.add_parser("ssh")
    s.add_argument("command", nargs=argparse.REMAINDER)
    s = sub.add_parser("delete")
    s.add_argument("-y", "--yes", action="store_true")
    a = p.parse_args(argv)
    for attr in ("profile", "run_name", "run"):
        v = getattr(a, attr, None)
        if attr == "profile" and v and not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$", v):
            sys.exit(f"not a profile: {v}")
        if attr in ("run_name", "run") and v and not RUN_RE.match(v):
            sys.exit(f"not a run name: {v}")
    extra = [x for x in getattr(a, "args", []) or [] if x != "--"]
    try:
        if a.cmd == "pipeline":
            sys.exit(pipeline(a.profile, extra, a.run_name, a.keep_vm, a.no_download, a.replace, a.flavor, a.resume))
        elif a.cmd == "create":
            create(a.profile, flavor=a.flavor)
        elif a.cmd == "status":
            status()
        elif a.cmd == "list":
            list_vms(a.images, a.flavors)
        elif a.cmd == "push":
            push()
        elif a.cmd == "setup":
            setup(a.profile)
        elif a.cmd == "check":
            sys.exit(check(a.full))
        elif a.cmd == "train":
            sys.exit(train(a.profile, extra, a.run_name, a.wait, upload=not a.no_upload, resume=a.resume))
        elif a.cmd == "logs":
            subprocess.run(ssh_base(current()["ip"]) + [f"tail -n 80 -f ~/{REMOTE_DIR}/training/outputs/_logs/train.log"])
        elif a.cmd == "upload":
            upload(a.run)
        elif a.cmd == "download":
            download(a.run, replace=a.replace)
        elif a.cmd == "handover":
            handover(a.run)
        elif a.cmd == "ssh":
            cmd = " ".join(a.command)
            sys.exit(subprocess.run(ssh_base(current()["ip"]) + ([cmd] if cmd else [])).returncode)
        elif a.cmd == "delete":
            delete(a.yes)
    except HyperstackError as e:
        sys.exit(f"Hyperstack: {e}")


if __name__ == "__main__":
    main()
