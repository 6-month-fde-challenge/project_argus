"""The dataset Lambda's files: deploy/terraform/.build/dataset/ (Terraform zips the folder, modules/functions).

    python deploy/dataset_bundle.py          # (re)build it; ops.py, the local rehearsal and CI do this before Terraform

What goes in: the handler (deploy/terraform/modules/functions/src/dataset.py), argus_sample_data/ingest.py, its SQL file
(sql/argus_dataset.sql) and the PostgreSQL driver pinned in argus_sample_data/requirements.txt. The driver is pure
Python, so the folder is the same on Windows, Linux and in CI: each pinned package is copied from this Python when it
is installed at that version (the test images), else installed with pip into the folder (no compiler, no platform).
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "argus_sample_data"
OUT = ROOT / "deploy" / "terraform" / ".build" / "dataset"
HANDLER = ROOT / "deploy" / "terraform" / "modules" / "functions" / "src" / "dataset.py"


def pins(path: Path = KIT / "requirements.txt") -> list[tuple[str, str]]:
    """name==version lines of the requirements file."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name, version = line.split("==")
            out.append((name.strip(), version.strip()))
    return out


def _copy_installed(name: str, version: str, out: Path) -> bool:
    """The installed distribution's files (as its RECORD lists them) -> out; False when not installed at `version`."""
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        return False
    if dist.version != version or not dist.files:
        return False
    for f in dist.files:
        parts = Path(str(f)).parts
        if ".." in parts or "__pycache__" in parts or str(f).endswith(".pyc"):
            continue
        dest = out / Path(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(dist.locate_file(f), dest)
    return True


def stamp() -> str:
    """What the folder is built from: when this is unchanged, the folder is too (no second pip run per command)."""
    h = hashlib.sha256()
    for f in (HANDLER, KIT / "ingest.py", KIT / "sql" / "argus_dataset.sql", KIT / "requirements.txt", Path(__file__)):
        h.update(f.read_bytes())
    return h.hexdigest()


def build(out: Path = OUT, quiet: bool = False, force: bool = False) -> Path:
    want = stamp()
    if not force and (out / ".stamp").is_file() and (out / ".stamp").read_text(encoding="utf-8") == want:
        return out
    if out.exists():
        shutil.rmtree(out)
    (out / "sql").mkdir(parents=True)
    shutil.copyfile(HANDLER, out / "dataset.py")
    shutil.copyfile(KIT / "ingest.py", out / "ingest.py")
    shutil.copyfile(KIT / "sql" / "argus_dataset.sql", out / "sql" / "argus_dataset.sql")
    missing = [f"{n}=={v}" for n, v in pins() if not _copy_installed(n, v, out)]
    if missing:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                        "--no-deps", "--no-compile", "--target", str(out), *missing], check=True)
    for cache in out.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    shutil.rmtree(out / "bin", ignore_errors=True)
    (out / ".stamp").write_text(want, encoding="utf-8")
    if not quiet:
        print(f"dataset Lambda bundle: {out} ({sum(1 for p in out.rglob('*') if p.is_file())} files)")
    return out


if __name__ == "__main__":
    build(force="--force" in sys.argv)
