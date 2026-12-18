"""The ARGUS Code Explorer (docs/explorer) stays complete and its code links stay valid.

- every code file of the repository is listed in docs/explorer/spec.json (a new module must be added there);
- every file the spec lists exists, and every code link (a search pattern) matches exactly one place;
- docs/explorer/data.js is what docs/explorer/build.py makes from spec.json (rebuilt after a change).
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("explorer_build", ROOT / "docs" / "explorer" / "build.py")
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)
SPEC = json.loads(build.SPEC.read_text(encoding="utf-8"))


def test_every_code_file_is_in_the_explorer():
    missing = build.uncovered(SPEC)
    assert not missing, "add these files to docs/explorer/spec.json:\n  " + "\n  ".join(missing)


def test_every_listed_file_exists_and_every_code_link_matches_once():
    _, problems = build.build(SPEC)
    assert not problems, "\n".join(problems)


def test_data_js_is_built_from_the_current_spec():
    data, _ = build.build(SPEC)
    assert build.DATA.read_text(encoding="utf-8") == build.render(data), (
        "docs/explorer/data.js is out of date: run python docs/explorer/build.py")


def test_a_pattern_that_matches_twice_is_refused(tmp_path, monkeypatch):
    (tmp_path / "x.py").write_text("def run(ctx):\n    pass\ndef run(ctx):\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", tmp_path)
    try:
        build.line_of("x.py", r"def run\(ctx")
    except ValueError as e:
        assert "matches 2 times" in str(e)
    else:
        raise AssertionError("a pattern matching twice must be refused: a code link would point at a guess")


def test_skipped_folders_are_never_entered(tmp_path, monkeypatch):
    """After a training run, training/.hf_cache holds links a Windows host cannot stat: the walk must not touch them."""
    import os
    import pathlib
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "training" / ".hf_cache" / "hub").mkdir(parents=True)
    (tmp_path / "training" / ".hf_cache" / "hub" / "blob.py").write_text("", encoding="utf-8")
    real_is_file, real_isfile = pathlib.Path.is_file, os.path.isfile
    def refuse(p, *a, **k):
        if ".hf_cache" in str(p):
            raise OSError(1920, "The file cannot be accessed by the system")
        return (real_is_file(p) if isinstance(p, pathlib.Path) else real_isfile(p))
    monkeypatch.setattr(pathlib.Path, "is_file", refuse)
    monkeypatch.setattr(os.path, "isfile", refuse)
    monkeypatch.setattr(build, "ROOT", tmp_path)
    assert build.code_files() == ["app.py"]
