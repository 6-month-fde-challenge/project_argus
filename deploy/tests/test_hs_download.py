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
    assert 'download(a.run, replace=a.replace)' in hs_src and "a.no_download, a.replace, a.flavor, a.resume)" in hs_src
    sys.path.insert(0, str(HYPERSTACK.parent))
    import ops_catalog as cat
    actions = cat.load(HYPERSTACK.parents[1])
    p = cat.validate(actions, "hs_download", {"run": "argus_x", "replace": True}, HYPERSTACK.parents[1])
    assert cat.render(actions, "hs_download", p, "windows")[0][-1] == "--replace"
    p = cat.validate(actions, "pipeline", {"profile": "prod", "run_name": "argus_202612", "replace": True},
                     HYPERSTACK.parents[1])
    argv = cat.render(actions, "pipeline", p, "linux")[0]
    assert argv[-2:] == ["--run-name=argus_202612", "--replace"]


def test_profiles_and_machines_hs_accepts(hs):
    import argparse
    (hs.root / "training" / "configs" / "fast.yaml").write_text("extends: base.yaml\n")
    assert [hs.profile_arg(p) for p in ("prod", "smoke", "fast")] == ["prod", "smoke", "fast"]
    for bad in ("base", "prod_a100", "nope", "../fast", "fast;id"):
        with pytest.raises(argparse.ArgumentTypeError):
            hs.profile_arg(bad)
    assert hs.flavor_arg("n3-A100x2") == "n3-A100x2"
    for bad in ("n3 A100", "-x", "a/b"):
        with pytest.raises(argparse.ArgumentTypeError):
            hs.flavor_arg(bad)


def test_the_vm_is_labelled_with_its_run_profile_machine_and_keep(hs, monkeypatch, tmp_path):
    """The AWS reaper finds a laptop VM's run by its labels, and never deletes one kept on purpose (--keep-vm)."""
    made = []

    class API:
        def ensure_environment(self, *a): pass
        def ensure_keypair(self, *a): pass
        def image_names(self, region): return []
        def create_vm(self, name, env, flavor, image, key, user_data=None, labels=None):
            made.append({"name": name, "flavor": flavor, "labels": labels})
            return {"id": 5}
    monkeypatch.setattr(hs, "api", lambda: API())
    monkeypatch.setattr(hs, "save_state", lambda s: None)
    monkeypatch.setattr(hs, "wait_active", lambda *a, **k: {"id": 5, "ip": "203.0.113.7"}, raising=False)
    key = tmp_path / "id_ed25519"
    key.write_text("k")
    (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAA me")
    monkeypatch.setattr(hs, "ssh_key", lambda: key, raising=False)
    monkeypatch.setenv("HYPERSTACK_FLAVOR", "n3-A100x1")
    try:
        hs.create("smoke", "argus_x", "n3-A100x2", keep=True)
    except (SystemExit, Exception):  # noqa: BLE001 - only the create call itself is under test
        pass
    assert made and made[0]["name"] == "argus-laptop-argus-x" and made[0]["flavor"] == "n3-A100x2"
    assert {"profile=smoke", "flavor=n3-A100x2", "run=argus_x", "keep=1"} <= set(made[0]["labels"])


def test_vms_this_machine_creates_are_named_argus_laptop(hs):
    src = (HYPERSTACK / "hs.py").read_text(encoding="utf-8")
    assert "name = vm_name(LAPTOP_PREFIX," in src and hs.LAPTOP_PREFIX == "argus-laptop"
    lam = (HYPERSTACK.parent / "terraform" / "modules" / "functions" / "src" / "retrain.py").read_text(encoding="utf-8")
    assert f'LAPTOP_PREFIX = "{hs.LAPTOP_PREFIX}"' in lam and 'PREFIX = "argus-train"' in lam   # the reaper's own


def test_an_unknown_override_stops_the_pipeline_before_a_vm_exists(hs, monkeypatch, capsys):
    """The trainer ignores a key it does not read: a typo in --set would bill a whole run with the default value. The
    command line checks the keys against the profile (extends merged), as the Operations page and the console do."""
    (hs.root / "training" / "configs" / "base.yaml").write_text("run_name: argus_base\npilot:\n  max_steps: 10\n"
                                                                 "lora: {r: 8, alpha: 16}\n")
    monkeypatch.setattr(hs, "create", lambda *a, **k: pytest.fail("a VM was created"))
    monkeypatch.setattr(hs, "rsh", lambda *a, **k: pytest.fail("the VM was asked to train"))
    for args, why in ((["--set=pilot.max_step=3"], "'max_step' is not a setting"),
                      (["--set", "nope=1"], "'nope' is not a setting"),
                      (["--set=lora=1"], "a whole section"), (["--set=novalue"], "key=value")):
        assert hs.pipeline("prod", args) == 1
        assert why in capsys.readouterr().out
        assert hs.train("smoke", args) == 1
        assert why in capsys.readouterr().out
    assert hs.override_problem("prod", ["--set=pilot.max_steps=3", "--set", "lora.r=16", "--stages", "x"]) == ""
    assert hs.set_items(["--set=a.b=1", "--set", "c=2", "--stages", "x"]) == ["a.b=1", "c=2"]


def test_the_hand_over_bundle_keeps_what_the_scoring_api_checks(tmp_path):
    """Bug: deploy/hyperstack/bundle.py (hs.py handover, a VM's train.sh) rewrote bundle.json with the files only; the
    feature version was lost and the scoring API refused every handed-over run ("trained on features of an unknown
    version"), on AWS too. The pipeline's values are kept; without its bundle they are read from the run."""
    sys.path.insert(0, str(HYPERSTACK))
    from bundle import build
    d = tmp_path / "argus_x"
    for path, body in {"report.json": "{}", "xgboost/model.json": "{}", "pilot/selected.json": '{"format": "fmt-v2"}',
                       "features/feature_refs.json": '{"feature_version": "argus-features-1.0.0"}',
                       "acceptance/verdict.json": '{"verdict": "GO", "served": "xgboost"}'}.items():
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        (d / path).write_text(body)
    m = build(d)                                                   # no bundle yet: read from the run's own files
    assert (m["feature_version"], m["verdict"], m["served_scorer"], m["prompt_format"]) == \
        ("argus-features-1.0.0", "GO", "xgboost", "fmt-v2")
    (d / "bundle.json").write_text(json.dumps({"feature_version": "argus-features-1.0.0", "prompt_format": "fmt-v1"}))
    (d / "pilot" / "selected.json").write_text('{"format": "fmt-v2"}')
    m = build(d)                                                   # the pipeline's own record wins
    assert m["prompt_format"] == "fmt-v1" and m["feature_version"] == "argus-features-1.0.0"
    assert json.loads((d / "bundle.json").read_text())["feature_version"] == "argus-features-1.0.0"
