"""MLflow approval (CRD 11, Architecture 5.2, MLOPS-06): the "production" alias on a version of the registered model
makes its run the GPU host's active run, a candidate only. refresh.sh's own promote() runs under bash with the real AWS
CLI against Floci's SSM; MLflow's registry REST API is a mock transport here (a non-AWS service, CLAUDE.md). The real
MLflow is exercised end to end by the AWS rehearsal (deploy/local/rehearse.py)."""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
TEMPLATE = DEPLOY / "terraform" / "modules" / "gpu_host" / "templates" / "gpu_refresh.sh.tftpl"


class MlflowStub:
    """GET registered-models/alias and POST model-versions/set-tag, as the GPU host calls them."""

    def __init__(self, version: str, run: str):
        self.alias = {"model_version": {"version": version, "tags": [{"key": "run", "value": run}]}}
        self.tags: dict = {}
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                ok = (self.path.startswith("/mlflow/api/2.0/mlflow/registered-models/alias?")
                      and "alias=production" in self.path and "name=argus-fraud" in self.path and stub.alias)
                self.send_response(200 if ok else 404)
                self.end_headers()
                self.wfile.write(json.dumps(stub.alias if ok else {"error_code": "RESOURCE_DOES_NOT_EXIST"}).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/mlflow/api/2.0/mlflow/model-versions/set-tag":
                    stub.tags[(body["version"], body["key"])] = body["value"]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/mlflow"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def functions(*names: str) -> str:
    tpl = TEMPLATE.read_text(encoding="utf-8")
    return "\n".join(re.search(rf"^{n}\(\) \{{.*?^\}}$", tpl, re.S | re.M).group(0).replace("$${", "${") for n in names)


# The GPU host has curl; the test image (python slim) does not. MLflow is not AWS, so a small real HTTP client stands
# in for it on PATH, taking exactly the flags promote() and mlflow_tag() pass (-fsS, --max-time, -X, -H, -d, -G,
# --data-urlencode): a real request to the MLflow stub, curl's exit codes (22 on an HTTP error with -f, 7 unreachable).
CURL = """#!/usr/bin/env python3
import sys, urllib.error, urllib.parse, urllib.request
args, method, headers, data, query, get, url, timeout, fail = sys.argv[1:], None, {}, None, [], False, None, 30, False
i = 0
while i < len(args):
    a = args[i]
    if a in ("-X", "-H", "-d", "--max-time", "--data-urlencode"):
        v = args[i + 1]; i += 1
        if a == "-X": method = v
        elif a == "-H": k, _, val = v.partition(":"); headers[k.strip()] = val.strip()
        elif a == "-d": data = v
        elif a == "--max-time": timeout = float(v)
        else: k, _, val = v.partition("="); query.append((k, val))
    elif a == "-G": get = True
    elif a.startswith("-"): fail = fail or "f" in a
    else: url = a
    i += 1
if get and query:
    url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query)
req = urllib.request.Request(url, data=None if get or data is None else data.encode(), headers=headers,
                             method=method or ("POST" if data is not None and not get else "GET"))
try:
    with urllib.request.urlopen(req, timeout=timeout) as r:
        sys.stdout.write(r.read().decode())
except urllib.error.HTTPError as e:
    sys.exit(22 if fail else 0)
except OSError:
    sys.exit(7)
"""


def promote(workdir: Path, mlflow_url: str, param: str, passes: int = 1) -> subprocess.CompletedProcess:
    bindir = workdir / ".bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "curl").write_text(CURL)
    (bindir / "curl").chmod(0o755)
    script = (f'ACTIVE_PARAM="{param}"; MLFLOW_URL="{mlflow_url}"; MODEL_NAME=argus-fraud; BUCKET=models\n'
              'awsr() { aws "$@"; }\nlog() { echo "$*"; }\n'
              f'cd "{workdir.as_posix()}"\n{functions("mlflow_tag", "promote")}\n' + "promote\n" * passes)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"} if shutil.which("curl") is None else None
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120, env=env)


@pytest.fixture
def active_param(floci):
    ssm = floci.client("ssm")
    name = f"/argus-test-{uuid.uuid4().hex[:8]}/active-run"
    ssm.put_parameter(Name=name, Value="old_run", Type="String")
    floci.on_cleanup(lambda: ssm.delete_parameter(Name=name))
    return name, lambda: ssm.get_parameter(Name=name)["Parameter"]["Value"]


def bundle(workdir: Path, run: str, status: str) -> None:
    (workdir / "outputs" / run).mkdir(parents=True)
    (workdir / "outputs" / run / "bundle.json").write_text(json.dumps({"run": run, "status": status}))


def test_the_host_runs_promote_on_every_pass_after_the_model_sync():
    tpl = TEMPLATE.read_text(encoding="utf-8")
    assert "sync_s3\npromote\nRUN=\"$(active_run)\"" in tpl
    assert 'MLFLOW_URL="${mlflow_url}"' in tpl and 'MODEL_NAME="${model_name}"' in tpl


def test_the_host_may_reach_mlflow_and_write_only_the_active_run():
    tf = DEPLOY / "terraform"
    gpu = (tf / "modules" / "gpu_host" / "main.tf").read_text(encoding="utf-8")
    puts = re.findall(r'Action = \["ssm:PutParameter"\], Resource = ([^ }]+)', gpu)
    assert puts == ["var.active_run_param.arn"]                      # no other parameter, no wildcard
    net = (tf / "modules" / "network" / "main.tf").read_text(encoding="utf-8")
    assert re.search(r"gpu-mlflow\s*=\s*\{ sg = local.sg.mlflow, port = 5000, from = local.sg.gpu \}", net)
    root = (tf / "main.tf").read_text(encoding="utf-8")
    assert re.search(r'module "gpu_host" \{[^}]*mlflow_url\s*=\s*local.mlflow_url', root, re.S)


@pytest.mark.parametrize("status, live", [("candidate", True), ("test", False), ("rejected", False),
                                          ("unverified", False)])
def test_the_production_alias_makes_only_a_candidate_the_active_run(floci, tmp_path, active_param, status, live):
    """A candidate's version in production becomes the active run (tagged "active since ..."); any other status is
    refused and tagged on the version, and the active run stays. The second pass does nothing (the alias did not
    move)."""
    param, active = active_param
    bundle(tmp_path, "argus_new", status)
    stub = MlflowStub("7", "argus_new")
    try:
        r = promote(tmp_path, stub.url, param, passes=2)
    finally:
        stub.close()
    assert r.returncode == 0, r.stderr
    assert active() == ("argus_new" if live else "old_run")
    tag = stub.tags[("7", "promotion")]
    assert tag.startswith("active since") if live else tag == f"refused: status {status} (only a candidate goes live)"
    assert r.stdout.count("MLflow:") == 1, r.stdout
    assert (tmp_path / "promoted.version").read_text().strip() == "7"


def test_a_promoted_run_not_synced_yet_is_tried_again_next_pass(floci, tmp_path, active_param):
    param, active = active_param
    stub = MlflowStub("3", "argus_later")
    try:
        r = promote(tmp_path, stub.url, param)
        assert r.returncode == 0 and "tried again next pass" in r.stdout, r.stdout + r.stderr
        assert not (tmp_path / "promoted.version").exists()          # not remembered: the next pass looks again
        bundle(tmp_path, "argus_later", "candidate")                 # the model sync brought it
        r = promote(tmp_path, stub.url, param)
    finally:
        stub.close()
    assert active() == "argus_later", r.stdout + r.stderr


def test_a_version_without_a_valid_run_tag_is_ignored_once(floci, tmp_path, active_param):
    param, active = active_param
    stub = MlflowStub("4", "../etc")                                 # not a run name
    try:
        r = promote(tmp_path, stub.url, param, passes=2)
    finally:
        stub.close()
    assert r.returncode == 0 and r.stdout.count("names no valid run") == 1, r.stdout
    assert active() == "old_run" and stub.tags[("4", "promotion")] == "refused: no run tag"


def test_no_alias_or_no_mlflow_changes_nothing(floci, tmp_path, active_param):
    param, active = active_param
    stub = MlflowStub("1", "argus_x")
    stub.alias = {}                                                  # nothing in production
    try:
        r = promote(tmp_path, stub.url, param)
    finally:
        stub.close()
    assert r.returncode == 0 and r.stdout == "", r.stdout
    assert promote(tmp_path, "", param).returncode == 0              # MLflow not configured: off
    assert active() == "old_run" and not (tmp_path / "promoted.version").exists()
