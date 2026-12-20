"""The model bundle manifest: outputs/<run>/bundle.json (TR-DEP-03, MLOPS-06).

Lists every file a deployment of the run needs (served models, calibrators, thresholds verdict, the feature
library's reference tables, the drift reference and the data-governance reports) with its SHA-256 and size, so the
serving side can check it loads exactly what acceptance judged. Written by the registry stage; also:

    python -m argus_ft.bundle outputs/<run>            write (or rewrite) bundle.json
    python -m argus_ft.bundle outputs/<run> --verify   check every listed file; exit 1 on any difference

Format:
    {"version": 1, "run": "<run>", "created_at": "<iso>", "status": "<registry status>", "verdict": "GO|NO-GO|null",
     "served_scorer": "scorer_student_fp8|xgboost", "prompt_format": "fmt-v1|fmt-v2", "feature_version": "<v>",
     "files": [{"path": "<relative to the run folder, / separated>", "sha256": "<hex>", "bytes": <int>}, ...],
     "total_bytes": <int>}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BUNDLE = "bundle.json"
# Paths inside outputs/<run>/ that make up a deployable bundle (folders are walked). Missing ones are skipped.
CONTENTS = [
    "xgboost/model.json", "calibration", "acceptance/verdict.json", "pilot/selected.json",
    "drift_reference.json", "features/feature_refs.json", "redact/report.json", "memorisation/report.json",
    "scorer_student/fp8", "explainer_student/awq",
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def bundle_files(run_dir: Path) -> list[Path]:
    out: list[Path] = []
    for rel in CONTENTS:
        p = run_dir / rel
        if p.is_dir():
            out += sorted(f for f in p.rglob("*") if f.is_file())
        elif p.is_file():
            out.append(p)
    return out


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


DEPLOYMENT_FIELDS = ("verdict", "served_scorer", "prompt_format", "feature_version")


def deployment_fields(run_dir: Path, prompt_format: str | None = None) -> dict:
    """What a deployment reads besides the files: the verdict, the served scorer, the prompt format and the feature
    version the scoring API checks (it refuses a run without a matching one). The hand-over's bundle
    (deploy/hyperstack/bundle.py) takes them from here too."""
    run_dir = Path(run_dir)
    verdict = _json(run_dir / "acceptance" / "verdict.json")
    refs = _json(run_dir / "features" / "feature_refs.json")
    selected = _json(run_dir / "pilot" / "selected.json")
    return {
        "verdict": verdict.get("verdict"),
        "served_scorer": verdict.get("served") or ("scorer_student_fp8" if (run_dir / "scorer_student" / "fp8").exists()
                                                   else "xgboost"),
        "prompt_format": prompt_format or selected.get("format") or "fmt-v1",
        "feature_version": refs.get("feature_version"),
    }


def write_bundle(run_dir: Path, status: str | None = None, prompt_format: str | None = None) -> dict:
    run_dir = Path(run_dir)
    files = [{"path": f.relative_to(run_dir).as_posix(), "sha256": sha256(f), "bytes": f.stat().st_size}
             for f in bundle_files(run_dir)]
    manifest = {
        "version": 1,
        "run": run_dir.name,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "status": status,
        **deployment_fields(run_dir, prompt_format),
        "files": files,
        "total_bytes": sum(f["bytes"] for f in files),
    }
    (run_dir / BUNDLE).write_text(json.dumps(manifest, indent=2))
    return manifest


def verify_bundle(run_dir: Path) -> list[str]:
    """Problems found (empty = every listed file is present with the recorded size and checksum)."""
    run_dir = Path(run_dir)
    manifest = _json(run_dir / BUNDLE)
    if not manifest:
        return [f"{BUNDLE} is missing or unreadable"]
    problems = [] if manifest.get("feature_version") else [f"{BUNDLE} has no feature_version (the API refuses the run)"]
    for f in manifest.get("files", []):
        p = run_dir / f["path"]
        if not p.is_file():
            problems.append(f"missing: {f['path']}")
        elif p.stat().st_size != f["bytes"] or sha256(p) != f["sha256"]:
            problems.append(f"changed: {f['path']}")
    return problems


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("run_dir")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    if args.verify:
        problems = verify_bundle(Path(args.run_dir))
        print("\n".join(problems) or "bundle ok")
        sys.exit(1 if problems else 0)
    m = write_bundle(Path(args.run_dir))
    print(f"{BUNDLE}: {len(m['files'])} files, {m['total_bytes'] / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
