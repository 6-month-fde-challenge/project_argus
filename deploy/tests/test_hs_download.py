"""hs.py download / pipeline: a run from the training VM never mixes with a local run of the same name.

Before: the VM's tar was unpacked on top of training/outputs/<run>, so files of an earlier run of that name (an LLM
scorer, say) stayed next to the report of the new one (a HYBRID run) and could be served. Now the download is unpacked
into training/outputs/_download_<run>, checked against bundle.json, and only then moved into place; an existing folder
is refused unless --replace, which swaps it out as a whole. The pipeline checks this before it creates a VM.
SSH is replaced by a local process that streams the tar the VM would; no VM, network or Hyperstack is involved."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HYPERSTACK = Path(__file__).resolve().parents[1] / "hyperstack"
STREAM = ("import sys, tarfile; t = tarfile.open(fileobj=sys.stdout.buffer, mode='w|gz'); "
          "t.add(sys.argv[1] + '/' + sys.argv[2], arcname=sys.argv[2]); t.close(); sys.exit(int(sys.argv[3]))")


@pytest.fixture
def hs(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("hs_download_under_test", HYPERSTACK / "hs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    root = tmp_path / "laptop"
    (root / "training" / "outputs").mkdir(parents=True)
    (root / "training" / "configs").mkdir(parents=True)
    (root / "training" / "configs" / "base.yaml").write_text("run_name: argus_base\n")
    (root / "training" / "configs" / "prod_a100.yaml").write_text("extends: base.yaml\nrun_name: argus_prod_a100\n")
    (root / "training" / "configs" / "smoke.yaml").write_text("extends: base.yaml\n")
    monkeypatch.setattr(mod, "ROOT", root)
    monkeypatch.setattr(mod, "current", lambda: {"ip": "203.0.113.7"})
    vm = tmp_path / "vm_outputs"
    vm.mkdir()
    mod.exit_code = 0
    monkeypatch.setattr(mod, "ssh_base", lambda ip: [sys.executable, "-c", STREAM, str(vm), mod.run_on_vm,
                                                     str(mod.exit_code)])
    mod.vm, mod.root = vm, root
    return mod


def vm_run(hs, name: str, files: dict[str, str]) -> None:
    """A finished run on the VM, with its bundle.json (as bundle.py writes it there before the tar)."""
    d = hs.vm / name
    for path, body in {"report.json": "{}", **files}.items():
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        (d / path).write_text(body)
    sys.path.insert(0, str(HYPERSTACK))
    from bundle import build
    (d / "bundle.json").write_text(json.dumps(build(d)))
    hs.run_on_vm = name


def local_files(hs, name: str) -> set[str]:
    d = hs.root / "training" / "outputs" / name
    return {p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()}


def leftovers(hs) -> list[str]:
    return [p.name for p in (hs.root / "training" / "outputs").iterdir() if p.name.startswith("_")]


def test_a_fresh_download_lands_checked_and_leaves_no_temporary_folder(hs):
    vm_run(hs, "argus_x", {"xgboost/model.json": "{}"})
    hs.download("argus_x")
    assert local_files(hs, "argus_x") == {"report.json", "xgboost/model.json", "bundle.json"}
    assert leftovers(hs) == []


def test_a_download_over_a_local_run_of_the_same_name_is_refused_and_changes_nothing(hs):
    old = hs.root / "training" / "outputs" / "argus_x" / "scorer_student" / "fp8"
    old.mkdir(parents=True)
    (old / "model.safetensors").write_text("the old run's scorer")
    vm_run(hs, "argus_x", {"xgboost/model.json": "{}"})                # the new run took the HYBRID branch
    with pytest.raises(SystemExit, match="already exists on this machine"):
        hs.download("argus_x")
    assert local_files(hs, "argus_x") == {"scorer_student/fp8/model.safetensors"}
    assert leftovers(hs) == []


def test_replace_swaps_the_old_run_out_as_a_whole(hs):
    """The bug: unpacked on top, the old run's scorer survived next to the new run's report."""
    old = hs.root / "training" / "outputs" / "argus_x" / "scorer_student" / "fp8"
    old.mkdir(parents=True)
    (old / "model.safetensors").write_text("the old run's scorer")
    vm_run(hs, "argus_x", {"xgboost/model.json": "{}"})
    hs.download("argus_x", replace=True)
    assert local_files(hs, "argus_x") == {"report.json", "xgboost/model.json", "bundle.json"}
    assert leftovers(hs) == []


def test_a_failed_or_corrupt_download_never_touches_the_local_folder(hs, monkeypatch):
    keep = hs.root / "training" / "outputs" / "argus_x"
    keep.mkdir()
    (keep / "report.json").write_text('{"old": true}')
    vm_run(hs, "argus_x", {"xgboost/model.json": "{}"})
    hs.exit_code = 255                                                 # SSH failed at the end
    with pytest.raises(SystemExit, match="download of argus_x failed"):
        hs.download("argus_x", replace=True)
    hs.exit_code = 0
    (hs.vm / "argus_x" / "xgboost" / "model.json").write_text("changed after bundle.json")
    with pytest.raises(SystemExit, match="does not match its bundle.json"):
        hs.download("argus_x", replace=True)
    assert (keep / "report.json").read_text() == '{"old": true}' and leftovers(hs) == []


def test_the_pipeline_refuses_before_creating_a_vm(hs, monkeypatch, capsys):
    created = []
    monkeypatch.setattr(hs, "create", lambda *a, **k: created.append(a))
    (hs.root / "training" / "outputs" / "argus_prod_a100").mkdir()
    assert hs.pipeline("prod", []) == 1
    assert "PIPELINE NOT STARTED" in capsys.readouterr().out and created == []
    assert hs.local_run_name("smoke") == "argus_base"                  # followed through extends:
    assert hs.local_run_name("prod", "argus_202612") == "argus_202612"
    assert hs.local_clash("argus_202612") is None


def test_the_replace_flag_reaches_the_command_line_and_the_ui():
    hs_src = (HYPERSTACK / "hs.py").read_text(encoding="utf-8")
    assert 'download(a.run, replace=a.replace)' in hs_src and "a.no_download, a.replace)" in hs_src
    sys.path.insert(0, str(HYPERSTACK.parent))
    import ops_catalog as cat
    actions = cat.load(HYPERSTACK.parents[1])
    p = cat.validate(actions, "hs_download", {"run": "argus_x", "replace": True}, HYPERSTACK.parents[1])
    assert cat.render(actions, "hs_download", p, "windows")[0][-1] == "--replace"
    p = cat.validate(actions, "pipeline", {"profile": "prod", "run_name": "argus_202612", "replace": True},
                     HYPERSTACK.parents[1])
    argv = cat.render(actions, "pipeline", p, "linux")[0]
    assert argv[-2:] == ["--run-name=argus_202612", "--replace"]


def test_vms_this_machine_creates_are_named_argus_laptop(hs):
    src = (HYPERSTACK / "hs.py").read_text(encoding="utf-8")
    assert "name = vm_name(LAPTOP_PREFIX," in src and hs.LAPTOP_PREFIX == "argus-laptop"
    lam = (HYPERSTACK.parent / "terraform" / "lambda" / "retrain.py").read_text(encoding="utf-8")
    assert f'LAPTOP_PREFIX = "{hs.LAPTOP_PREFIX}"' in lam and 'PREFIX = "argus-train"' in lam   # the reaper's own
