#!/usr/bin/env python3
"""Write a run's hand-over manifest: training/outputs/<run>/bundle.json (standard library only: runs on the training
VM's host python, on a laptop, and inside the AWS registrar Lambda for the same rules).

    python3 deploy/hyperstack/bundle.py training/outputs/argus_prod_a100        # writes bundle.json, prints a summary
    python3 deploy/hyperstack/bundle.py training/outputs/argus_prod_a100 --verify   # checks the files against it

bundle.json = {run, created, status, status_reason, files: [{path, bytes, sha256}], excluded}. The bundle is the run
folder without training intermediates (checkpoints, optimizer / scheduler / RNG states); `status` comes from the one
status rule (training/argus_ft/run_status.py: candidate | rejected | unverified | test). The S3 upload sends bundle.json
LAST, so the registrar only ever sees complete bundles; it re-checks every sha256 before registering.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import time
from pathlib import Path

# relative paths left out of the bundle (fnmatch, "*" also matches "/"): the same patterns as the S3 upload's --exclude
EXCLUDE = ("*checkpoint-*", "*optimizer.pt", "*scheduler.pt", "*rng_state*", "*.lock", "bundle.json", "*/__pycache__/*")
RUN_STATUS = Path(__file__).resolve().parents[2] / "training" / "argus_ft" / "run_status.py"


# the code a training VM / the AWS GPU host needs (code_tar): never data, runs, caches or secrets
CODE_SKIP = ("training/data", "training/outputs", "training/.hf_cache", "__pycache__", ".pytest_cache", ".env")
TEXT = (".sh", ".py", ".yaml", ".yml", ".txt", ".json", ".md", ".cfg", ".toml", ".ini", ".tftpl", "")


def code_tar(root: Path, tops: tuple[str, ...], skip: tuple[str, ...] = CODE_SKIP) -> bytes:
    """A .tar.gz of root/<top> for each top (file or folder), LF line endings for text files (a Windows checkout must
    not break bash on Linux), scripts executable."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for top in tops:
            base = root / top
            for p in [base] if base.is_file() else sorted(base.rglob("*")):
                rel = p.relative_to(root).as_posix()
                if not p.is_file() or any(rel.startswith(s) or f"/{s}/" in f"/{rel}" or rel.endswith(f"/{s}")
                                          for s in skip):
                    continue
                data = p.read_bytes()
                if p.suffix in TEXT and b"\0" not in data[:8192]:
                    data = data.replace(b"\r\n", b"\n")
                info = tarfile.TarInfo(rel)
                info.size, info.mtime = len(data), int(p.stat().st_mtime)
                info.mode = 0o755 if p.suffix == ".sh" else 0o644
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def excluded(rel: str) -> bool:
    return any(fnmatch.fnmatch(rel, p) for p in EXCLUDE)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def files(run_dir: Path) -> list[dict]:
    out = []
    for p in sorted(run_dir.rglob("*")):
        rel = p.relative_to(run_dir).as_posix()
        if p.is_file() and not excluded(rel):
            out.append({"path": rel, "bytes": p.stat().st_size, "sha256": sha256(p)})
    return out


def load_run_status(path: Path = RUN_STATUS):
    spec = importlib.util.spec_from_file_location("argus_run_status", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build(run_dir: Path) -> dict:
    run_dir = Path(run_dir)
    if not (run_dir / "report.json").is_file():
        sys.exit(f"{run_dir}: no report.json (the run did not finish)")
    status, reason = load_run_status().status(run_dir)
    manifest = {"run": run_dir.name, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "status": status,
                "status_reason": reason, "files": files(run_dir), "excluded": list(EXCLUDE)}
    (run_dir / "bundle.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return manifest


def verify(run_dir: Path) -> list[str]:
    """-> problems (empty = every listed file is present with its size and sha256)."""
    manifest = json.loads((Path(run_dir) / "bundle.json").read_text(encoding="utf-8"))
    bad = []
    for f in manifest["files"]:
        p = Path(run_dir) / f["path"]
        if not p.is_file():
            bad.append(f"missing {f['path']}")
        elif p.stat().st_size != f["bytes"] or sha256(p) != f["sha256"]:
            bad.append(f"changed {f['path']}")
    return bad


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--verify", action="store_true", help="check the files against an existing bundle.json")
    a = ap.parse_args(argv)
    if a.verify:
        bad = verify(Path(a.run_dir))
        print("\n".join(bad) if bad else "bundle verified")
        sys.exit(1 if bad else 0)
    m = build(Path(a.run_dir))
    size = sum(f["bytes"] for f in m["files"]) / 1e9
    print(f"bundle.json: {m['run']} status {m['status']}" + (f" ({m['status_reason']})" if m["status_reason"] else "")
          + f", {len(m['files'])} files, {size:.2f} GB")


if __name__ == "__main__":
    main()
