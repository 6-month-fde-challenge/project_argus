"""deploy/check.py: the one health check of this machine (Windows: .\\argus.ps1 check, Linux: bash
deploy/compose/check.sh, UI: Operations -> Health check). Docker and the GPU are replaced by a recording `run`, the
repository by a temporary folder: nothing here starts a container or touches the real checkout."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
ROOT = DEPLOY.parent
sys.path.insert(0, str(DEPLOY))


@pytest.fixture
def check(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("check_under_test", DEPLOY / "check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls: list[list[str]] = []

    def fake_run(cmd, env=None, timeout=1800):
        calls.append(list(cmd))
        if cmd[0] == "nvidia-smi":
            return subprocess.CompletedProcess(cmd, 0, "RTX test, 1 MiB, 4096 MiB, 0 %\n", "")
        if cmd[:3] == ["docker", "container", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, "", "No such container")
        if cmd[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(cmd, 0, "29.0.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "1 passed\n", "")

    monkeypatch.setattr(mod, "run", fake_run)
    monkeypatch.setattr(mod, "get", lambda url, timeout=3: None)          # no service answers
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    for k in ("SUPABASE_URL", "SUPABASE_KEY", "ARGUS_PROFILE", "HF_TOKEN", "SCORING_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    mod.calls = calls
    return mod


def test_full_removes_its_test_images_and_never_uses_compose_run(check):
    """The old check.sh built argus-platform:test / argus-stream:test and left them, and used `docker compose run`
    (which leaves the compose network behind)."""
    rep = check.Report()
    check.full_section(rep, {"ARGUS_PROFILE": "smoke", "HF_TOKEN": "hf-value-never-on-a-command-line"})
    assert check.calls[-1] == ["docker", "rmi", "-f", *check.TEST_IMAGES.values()]
    assert check.calls[-2][-1] == "down" and check.calls[-2][-2].endswith("test_floci.py")
    suite_runs = [c for c in check.calls if "pytest" in c]
    assert len(suite_runs) == 2 and all(["--network", "argus-test"] == c[3:5] for c in suite_runs)
    assert not [c for c in check.calls if "compose" in c]
    assert all(c[:3] != ["docker", "run", "--rm"] or "--rm" in c for c in check.calls)
    assert "hf-value-never-on-a-command-line" not in json.dumps(check.calls)        # the token goes by name only
    assert ["-e", "HF_TOKEN"] == next(c for c in check.calls if "argus_ft.prefetch" in c)[3:5]


def test_full_removes_the_test_images_even_when_a_suite_fails(check, monkeypatch):
    def failing(cmd, env=None, timeout=1800):
        check.calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, "", "boom")
    monkeypatch.setattr(check, "run", failing)
    rep = check.Report()
    check.full_section(rep, {})
    assert rep.fails >= 1 and check.calls[-1][:3] == ["docker", "rmi", "-f"] and check.calls[-2][-1] == "down"


def test_full_leaves_a_test_emulator_it_did_not_start_alone(check, monkeypatch, capsys):
    """Never remove what another session started (CLAUDE.md): a running argus-test-floci means a test run is on."""
    def running(cmd, env=None, timeout=1800):
        check.calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "[]", "")      # every container inspect succeeds
    monkeypatch.setattr(check, "run", running)
    check.suites(check.Report())
    assert check.calls == [["docker", "container", "inspect", "argus-test-floci"]]
    assert "left alone" in capsys.readouterr().out


def test_env_keys_are_reported_by_presence_never_by_value(check, tmp_path, capsys):
    (tmp_path / ".env").write_text("SUPABASE_URL=https://x.supabase.co\nSUPABASE_KEY=very-secret-value\n"
                                   "ARGUS_SCORING_TOKEN=tok-aaaaaaaaaaaaaaaa\nREDIS_PASSWORD=\n", encoding="utf-8")
    rep = check.Report()
    check.env_section(rep, check.read_env(tmp_path / ".env"))
    out = capsys.readouterr().out
    assert "very-secret-value" not in out and "tok-aaaa" not in out and "x.supabase.co" not in out
    assert "SUPABASE_KEY set" in out and "REDIS_PASSWORD missing" in out and "ARGUS_SCORING_ADMIN_TOKEN missing" in out
    assert rep.fails == 2


def test_the_template_placeholder_is_not_a_key(check, tmp_path):
    rep = check.Report()
    check.env_section(rep, {"SUPABASE_URL": "https://<project-ref>.supabase.co", "SUPABASE_KEY": "<supabase-key>"})
    assert rep.fails == 1 + 2 + 3                  # no .env file, the two placeholders, the three generated keys


def test_data_runs_and_a_failed_stage_are_reported(check, tmp_path, capsys):
    sft = tmp_path / "training" / "data" / "raw" / "training" / "sft"
    for split in ("train", "validation"):
        (sft / split).mkdir(parents=True)
        (sft / split / "part-00001.jsonl.gz").write_bytes(b"")
    run = tmp_path / "training" / "outputs" / "argus_x"
    run.mkdir(parents=True)
    (run / "report.json").write_text(json.dumps({"stages": {"pilot": {"status": "ok"}, "cpt": {"status": "failed"}}}))
    rep = check.Report()
    check.data_section(rep, docker_ok=False)
    check.runs_section(rep)
    out = capsys.readouterr().out
    assert "sft/holdout missing" in out and "argus_x: 2 stages, FAILED at cpt" in out
    assert rep.fails == 1 + 4                      # holdout + the four table snapshots


def test_a_training_vm_left_by_this_machine_is_reported_and_a_day_old_one_fails(check, tmp_path, capsys):
    """Backlog: VMs started from this machine (hs.py) bill until deleted; one nothing deletes must be visible."""
    import time
    rep = check.Report()
    check.training_vm_section(rep)                                  # no state file: nothing to say
    assert capsys.readouterr().out == "" and rep.fails == 0
    state = tmp_path / "training" / "outputs" / "_deploy" / "hyperstack_vm.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"id": 9, "name": "argus-laptop-x", "flavor": "n3-A100x2", "run": "x",
                                 "created": time.time() - 3600}))
    check.training_vm_section(rep)
    out = capsys.readouterr().out
    assert "argus-laptop-x (n3-A100x2, run x) is up 1.0 h" in out and "hs.py" in out and rep.fails == 0
    state.write_text(json.dumps({"id": 9, "name": "argus-laptop-x", "created": time.time() - 30 * 3600}))
    check.training_vm_section(rep)
    assert rep.fails == 1


def test_a_whole_run_writes_nothing_and_exits_1_on_a_problem(check, tmp_path):
    before = sorted(p.name for p in tmp_path.rglob("*"))
    assert check.main([]) == 1                     # an empty folder: .env, data and keys missing
    assert sorted(p.name for p in tmp_path.rglob("*")) == before
    assert check.main(["--bogus"]) == 2


def test_windows_linux_and_the_ui_run_the_same_check():
    import ops_catalog as cat
    ps1 = (ROOT / "argus.ps1").read_text(encoding="utf-8")
    assert '"check" { Run ("python deploy/check.py "' in ps1
    assert 'exec python3 "$(dirname "$0")/../check.py" "$@"' in (DEPLOY / "compose" / "check.sh").read_text()
    actions = cat.load(ROOT)
    p = cat.validate(actions, "check", {"full": True}, ROOT)
    assert cat.render(actions, "check", p, "linux")[0] == ["python3", "deploy/check.py", "--full"]
    assert cat.render(actions, "check", p, "windows")[0] == cat.POWERSHELL + ["check", "--full"]


def test_a_missing_image_is_a_fail_and_its_size_comes_from_docker_images(check, monkeypatch, capsys):
    """`docker image ls <name>` exits 0 with no output when the image is missing."""
    def images(cmd, env=None, timeout=1800):
        check.calls.append(list(cmd))
        present = cmd[:3] == ["docker", "image", "ls"] and cmd[3] != "argus-stream:latest"
        return subprocess.CompletedProcess(cmd, 0, "14.5GB, built 2 hours ago\n" if present else "", "")
    monkeypatch.setattr(check, "run", images)
    rep = check.Report()
    check.data_section(rep, docker_ok=True)
    out = capsys.readouterr().out
    assert "image argus-training (14.5GB, built 2 hours ago)" in out and "image argus-stream missing" in out


def test_the_emulator_names_match_test_floci(check):
    sys.path.insert(0, str(DEPLOY / "local"))
    import test_floci
    assert (check.FLOCI_NAME, check.FLOCI_NETWORK, check.FLOCI_URL) == (test_floci.NAME, test_floci.NETWORK, test_floci.URL)
