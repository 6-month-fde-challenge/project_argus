"""hs.py: an SSH call that stops answering never stalls the pipeline, and never gets the VM of a finished run deleted.

Before: rsh() waited on ssh without a limit. On a real run (argus_prod_l40, 2026-12-21) one `tail` of the training log
hung for 2.5 hours: training had finished, but the pipeline never saw it, so nothing was downloaded and the VM billed
on; a later `push` hung the same way. Now short queries stop after SSH_QUERY_TIMEOUT_S and `follow` retries; the
"is the finished run on the VM?" check only says no on a clear no, so a dead link keeps the VM instead of deleting it.
SSH is replaced by a local Python process (one that hangs, or answers); no VM, network or Hyperstack is involved."""
from __future__ import annotations

import importlib.util
import sys
import time
import types
from pathlib import Path

import pytest

HYPERSTACK = Path(__file__).resolve().parents[1] / "hyperstack"
# the stand-in for ssh: each call takes the next behaviour from the script file ("hang" or "exit <code> <stdout>")
FAKE_SSH = ("import sys, time, pathlib; p = pathlib.Path(sys.argv[1]); steps = p.read_text().splitlines(); "
            "step, rest = steps[0], steps[1:] or steps[:1]; p.write_text('\\n'.join(rest)); "
            "time.sleep(30) if step == 'hang' else None; _, code, *out = step.split(' ', 2); "
            "sys.stdout.write(out[0] if out else ''); sys.exit(int(code))")


@pytest.fixture
def hs(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("hs_timeout_under_test", HYPERSTACK / "hs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    script = tmp_path / "ssh_steps.txt"
    monkeypatch.setattr(mod, "current", lambda: {"ip": "203.0.113.7"})
    monkeypatch.setattr(mod, "ssh_base", lambda ip: [sys.executable, "-c", FAKE_SSH, str(script)])
    monkeypatch.setattr(mod, "SSH_QUERY_TIMEOUT_S", 1)
    # follow's minute between polls, skipped (only hs.py's reference to `time` is replaced, not the module)
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(time=time.time, sleep=lambda s: None))
    mod.steps = lambda *lines: script.write_text("\n".join(lines))
    return mod


def test_a_hanging_call_is_stopped_at_its_timeout(hs):
    hs.steps("hang")
    r = hs.rsh("tail -n +1 train.log", check=False, capture=True, timeout=1)
    assert r.returncode == hs.SSH_TIMED_OUT and r.stdout == b""
    hs.steps("hang")
    with pytest.raises(SystemExit, match="no answer within 1 s"):
        hs.rsh("mkdir -p x", timeout=1)


def test_follow_retries_after_a_hung_poll_and_still_sees_the_end_of_training(hs, capsys):
    hs.steps("hang", "exit 0 [train.sh] finished with exit code 0")
    assert hs.follow(max_hours=1) == 0
    out = capsys.readouterr().out
    assert "did not answer within 1 s" in out and "finished with exit code 0" in out


@pytest.mark.parametrize("answers, on_vm", [
    (["exit 0"], True),                 # the run is there
    (["exit 1"], False),                # a clear no: nothing to keep
    (["hang", "exit 1"], False),        # one dead poll, then a clear no
    (["hang", "exit 255", "hang"], True),   # never a clear answer: assume it is there, keep the VM
])
def test_only_a_clear_no_means_the_finished_run_is_not_on_the_vm(hs, answers, on_vm):
    hs.steps(*answers)
    assert hs._run_on_vm("argus_prod_x") is on_vm
