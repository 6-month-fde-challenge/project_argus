"""The operations agent and its catalogue: what the UI can make the host run, and nothing else."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEPLOY))
import agent as agent_mod  # noqa: E402
import ops_catalog as cat  # noqa: E402


@pytest.fixture
def repo(tmp_path):
    """A repository layout with two runs and two profiles."""
    (tmp_path / "deploy").mkdir()
    for run in ("argus_prod_a100", "argus_smoke", "_scoring", "mlruns"):
        (tmp_path / "training" / "outputs" / run).mkdir(parents=True)
    (tmp_path / "training" / "configs").mkdir(parents=True)
    for name in ("prod_a100", "smoke"):
        (tmp_path / "training" / "configs" / f"{name}.yaml").write_text("run_name: x\n")
    return tmp_path


def real_actions():
    return json.loads((DEPLOY / "ops_actions.json").read_text(encoding="utf-8"))["actions"]


# ------------------------------------------------------------------ catalogue
def test_every_action_of_the_catalogue_is_well_formed():
    known_types = {"run", "runs", "run_name", "profile", "vm_profile", "serving_config", "int", "bool", "services",
                   "choice", "overrides", "flavor"}
    for name, a in real_actions().items():
        assert a["label"] and a["group"] and a["description"], name
        assert a.get("approval") in (None, "production"), name
        assert a.get("linux") or a.get("windows"), name
        for p, spec in a["params"].items():
            assert spec["type"] in known_types, (name, p)
            if spec["type"] == "services":
                assert spec["options"], (name, p)
        for os_name in ("linux", "windows"):  # every placeholder names a parameter
            for tok in (a.get(os_name) or []) + list((a.get("env") or {}).values()):
                for m in cat.PLACEHOLDER.finditer(tok):
                    assert m.group(1) in a["params"], (name, tok)


def test_validation_rejects_anything_the_catalogue_does_not_allow(repo):
    actions = real_actions()
    with pytest.raises(cat.ActionError, match="unknown action"):
        cat.validate(actions, "rm_rf", {}, repo)
    with pytest.raises(cat.ActionError, match="unknown parameters"):
        cat.validate(actions, "serve", {"run": "argus_prod_a100", "cmd": "id"}, repo)
    for bad in ("argus_missing", "../etc", "_scoring", "mlruns", "a; reboot"):
        with pytest.raises(cat.ActionError):
            cat.validate(actions, "serve", {"run": bad}, repo)
    with pytest.raises(cat.ActionError, match="required"):
        cat.validate(actions, "serve", {}, repo)
    with pytest.raises(cat.ActionError):
        cat.validate(actions, "apply", {"services": ["scoring", "postgres"]}, repo)
    with pytest.raises(cat.ActionError):
        cat.validate(actions, "loadtest", {"run": "argus_prod_a100", "config": "configs/prod_a100.yaml", "rps": 0, "duration": 30}, repo)
    with pytest.raises(cat.ActionError):
        cat.validate(actions, "loadtest", {"run": "argus_prod_a100", "config": "../../etc/passwd", "rps": 5, "duration": 30}, repo)
    with pytest.raises(cat.ActionError):
        cat.validate(actions, "check", {"full": "yes"}, repo)  # a bool must be a bool
    for bad in ("nope", "prod_a100", "base", "smoke; id", "../smoke"):   # prod, smoke or another existing profile
        with pytest.raises(cat.ActionError):
            cat.validate(actions, "pipeline", {"profile": bad}, repo)
    assert cat.validate(actions, "pipeline", {"profile": "prod"}, repo) == {
        "profile": "prod", "run_name": None, "overrides": None, "flavor": None, "resume": False, "keep_vm": False,
        "replace": False}
    # a run that exists only on the training VM / in S3: a valid name is enough, never a path or a reserved name
    assert cat.validate(actions, "hs_download", {"run": "argus_202612"}, repo)["run"] == "argus_202612"
    assert cat.validate(actions, "aws_serve", {"run": "argus_202612"}, repo)["run"] == "argus_202612"
    for bad in ("../x", "_scoring", "mlruns", "Bad", "a b"):
        with pytest.raises(cat.ActionError):
            cat.validate(actions, "aws_serve", {"run": bad}, repo)
    assert actions["aws_serve"]["approval"] == "production"


def test_a_hyperstack_run_takes_a_saved_profile_overrides_a_machine_and_resume(repo):
    """Backlog: what the AWS console can start, a run from this machine can too (hs.py pipeline), from the UI."""
    actions = real_actions()
    (repo / "training" / "configs" / "fast.yaml").write_text("extends: base.yaml\n")
    p = cat.validate(actions, "pipeline", {"profile": "fast", "overrides": [" pilot.lr=1e-4", "", "note=a b"],
                                           "flavor": "n3-A100x2", "resume": True}, repo)
    assert p["overrides"] == ["pilot.lr=1e-4", "note=a b"]
    argv = cat.render(actions, "pipeline", p, "linux")[0]
    assert argv[3:] == ["--profile", "fast", "--flavor=n3-A100x2", "--resume", "--", "--set=pilot.lr=1e-4",
                        "--set=note=a b"]
    assert "--" not in cat.render(actions, "pipeline", cat.validate(actions, "pipeline", {"profile": "prod"}, repo),
                                  "linux")[0]                                  # no overrides: no separator
    for bad in (["noequals"], ["a=1\nb=2"], ["-x=1"], "a=1", [f"k{i}=1" for i in range(41)], [1]):
        with pytest.raises(cat.ActionError):
            cat.validate(actions, "pipeline", {"profile": "prod", "overrides": bad}, repo)
    for bad in ("n3 A100", "-x", "a;b", "x" * 70):
        with pytest.raises(cat.ActionError):
            cat.validate(actions, "pipeline", {"profile": "prod", "flavor": bad}, repo)
    p = cat.validate(actions, "hs_flavors", {}, repo)
    assert cat.render(actions, "hs_flavors", p, "windows")[0] == ["python", "deploy/hyperstack/hs.py", "list", "--flavors"]


def test_commands_are_rendered_the_same_way_the_ui_shows_them(repo):
    actions = real_actions()
    p = cat.validate(actions, "pipeline", {"profile": "prod"}, repo)
    argv, env = cat.render(actions, "pipeline", p, "linux")
    assert argv == ["python3", "deploy/hyperstack/hs.py", "pipeline", "--profile", "prod"] and env == {}
    assert cat.preview(argv, env, "linux") == "python3 deploy/hyperstack/hs.py pipeline --profile prod"
    p = cat.validate(actions, "pipeline", {"profile": "smoke", "keep_vm": True}, repo)
    argv, _ = cat.render(actions, "pipeline", p, "windows")   # Hyperstack runs from the laptop too (API + SSH)
    assert argv == ["python", "deploy/hyperstack/hs.py", "pipeline", "--profile", "smoke", "--keep-vm"]

    assert cat.validate(actions, "apply", {"services": ["vllm-scorer", "redis"]}, repo)["services"] == ["vllm-scorer", "redis"]
    p = cat.validate(actions, "apply", {"services": ["scoring", "platform", "scoring"]}, repo)
    assert p["services"] == ["scoring", "platform"]  # de-duplicated, order kept
    argv, _ = cat.render(actions, "apply", p, "windows")
    assert argv == cat.POWERSHELL + ["apply", "scoring", "platform"]
    assert cat.preview(argv, {}, "windows") == ".\\argus.ps1 apply scoring platform"

    p = cat.validate(actions, "check", {}, repo)
    assert cat.render(actions, "check", p, "linux")[0] == ["python3", "deploy/check.py"]  # no --full
    p = cat.validate(actions, "hs_check", {"full": True}, repo)
    assert cat.render(actions, "hs_check", p, "linux")[0] == ["python3", "deploy/hyperstack/hs.py", "check", "--full"]
    p = cat.validate(actions, "scenarios", {"config": "configs/prod_a100.yaml"}, repo)
    argv = cat.render(actions, "scenarios", p, "linux")[0]
    assert argv[-4:] == ["--config", "configs/prod_a100.yaml", "--url", "http://localhost:8080"] and "--run" not in argv
    p = cat.validate(actions, "prefetch", {"profile": "prod_a100"}, repo)
    assert "configs/prod_a100.yaml" in cat.render(actions, "prefetch", p, "linux")[0]


def test_the_rehearsal_action_opens_the_floci_web_console_unless_told_not_to(repo):
    """Floci's web console comes with the rehearsal: the UI's Rehearse action passes --no-ui (and --keep) only when
    ticked, the same flags as `.\\argus.ps1 aws-local up --keep --no-ui`."""
    actions = real_actions()
    p = cat.validate(actions, "aws_local", {"command": "up"}, repo)
    assert cat.render(actions, "aws_local", p, "linux")[0] == ["python3", "deploy/local/rehearse.py", "up"]
    p = cat.validate(actions, "aws_local", {"command": "up", "keep": True, "no_ui": True}, repo)
    assert cat.render(actions, "aws_local", p, "linux")[0] == ["python3", "deploy/local/rehearse.py", "up", "--keep",
                                                               "--no-ui"]
    argv, _ = cat.render(actions, "aws_local", p, "windows")
    assert argv == cat.POWERSHELL + ["aws-local", "up", "--keep", "--no-ui"]


def test_a_zero_is_a_value_not_an_empty_one():
    assert cat._render_token("{n}", {"n": 0}) == ["0"]
    assert cat._render_token("x={n}", {"n": 0}) == ["x=0"]
    assert cat._render_token("{n}", {"n": None}) == [] and cat._render_token("{f?--full}", {"f": False}) == []


# ------------------------------------------------------------------ agent
def fake_catalogue(repo: Path, extra: dict | None = None) -> None:
    py = sys.executable
    actions = {
        "hello": {"label": "Hello", "group": "Test", "description": "prints", "approval": None, "timeout_min": 5,
                  "params": {"run": {"type": "run", "required": True, "label": "run"}},
                  "env": {"WHO": "{run}"},
                  "linux": [py, "-c", "import os; print('hello', os.environ['WHO'])"],
                  "windows": [py, "-c", "import os; print('hello', os.environ['WHO'])"]},
        "fail": {"label": "Fail", "group": "Test", "description": "exits 3", "approval": None, "timeout_min": 5,
                 "params": {}, "linux": [py, "-c", "import sys; sys.exit(3)"], "windows": [py, "-c", "import sys; sys.exit(3)"]},
        **(extra or {}),
    }
    (repo / "deploy" / "ops_actions.json").write_text(json.dumps({"actions": actions}))


def queue(ops: Path, rid: str, action: str, params: dict, created: str) -> Path:
    (ops / "actions").mkdir(parents=True, exist_ok=True)
    f = ops / "actions" / f"{rid}.json"
    f.write_text(json.dumps({"id": rid, "action": action, "params": params, "status": "queued", "created": created}))
    return f


def test_the_agent_runs_the_queue_in_order_and_reports_each_result(repo):
    fake_catalogue(repo)
    ops = repo / "training" / "outputs" / "_platform" / "ops"
    a = queue(ops, "000000000001aaaa", "hello", {"run": "argus_prod_a100"}, "2026-01-01T00:00:01Z")
    b = queue(ops, "000000000002bbbb", "fail", {}, "2026-01-01T00:00:02Z")
    c = queue(ops, "000000000003cccc", "hello", {"run": "../etc"}, "2026-01-01T00:00:03Z")   # refused by the agent
    d = queue(ops, "000000000004dddd", "hello", {"run": "argus_smoke"}, "2026-01-01T00:00:04Z")
    d.with_suffix(".cancel").write_text("x")                                                    # cancelled before it ran
    ag = agent_mod.Agent(ops, repo)
    while item := ag.next_queued():
        ag.execute(*item)
    ra, rb, rc, rd = (json.loads(f.read_text()) for f in (a, b, c, d))
    assert ra["status"] == "succeeded" and ra["exit_code"] == 0 and "hello argus_prod_a100" in a.with_suffix(".log").read_text()
    assert ra["command"] and ra["started"] and ra["finished"]  # the exact command is recorded for the UI
    assert rb["status"] == "failed" and rb["exit_code"] == 3
    assert rc["status"] == "failed" and "refused by the agent" in rc["message"]
    assert rd["status"] == "cancelled"
    ag.beat()
    beat = json.loads((ops / "agent.json").read_text())
    assert beat["running"] is None and beat["os"] in ("linux", "windows")


def test_an_action_cut_off_by_a_restart_is_reported_never_rerun(repo):
    fake_catalogue(repo)
    ops = repo / "training" / "outputs" / "_platform" / "ops"
    f = queue(ops, "000000000005eeee", "hello", {"run": "argus_prod_a100"}, "2026-01-01T00:00:05Z")
    f.write_text(json.dumps({**json.loads(f.read_text()), "status": "running"}))
    ag = agent_mod.Agent(ops, repo)
    ag.recover()
    assert json.loads(f.read_text())["status"] == "failed" and ag.next_queued() is None


def test_agent_status_reads_the_heartbeat(repo, capsys):
    ops = repo / "ops"
    assert agent_mod.status(ops) == 1
    ops.mkdir()
    agent_mod.write_json(ops / "agent.json", {"pid": 1, "host": "vm", "beat": 0, "running": None})
    assert agent_mod.status(ops) == 1 and "NOT running" in capsys.readouterr().out
