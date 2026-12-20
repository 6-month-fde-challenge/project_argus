"""One data source: the dataset lives in this repository (argus_sample_data) and, on AWS, in the stack's data bucket
and RDS database. The hosted database the project used before is gone from every file, file name and document (the
text inside .xlsx / .pptx / .docx included); its name is assembled here so this file does not carry it either.
The git-ignored .env is the operator's own file and is not looked at (CLAUDE.md: keys by presence only)."""
from __future__ import annotations

import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OLD = "supa" + "base"
SKIP_DIRS = {".git", "node_modules", ".terraform", ".build", "__pycache__", ".hf_cache", ".pytest_cache", "dist",
             ".venv", "mlruns"}
SKIP_UNDER = ("training/data", "training/outputs")       # prepared data and run outputs: git-ignored, machine-local
BINARY = {".gz", ".parquet", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".woff", ".woff2", ".ttf", ".zip",
          ".mp4", ".webm", ".safetensors", ".bin", ".pt", ".tar", ".whl", ".pyc", ".emf", ".wmf"}
OFFICE = {".xlsx", ".pptx", ".docx"}


def files():
    for folder, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS
                   and not (Path(folder) / d).relative_to(ROOT).as_posix().startswith(SKIP_UNDER)]
        for name in names:
            if name == ".env" or (name.startswith(".env.") and name != ".env.example") or name.startswith("~$"):
                continue                                  # the operator's .env; an open Office document's lock file
            yield Path(folder) / name


def text_of(path: Path) -> str:
    if path.suffix.lower() in OFFICE:
        with zipfile.ZipFile(path) as z:
            return " ".join(z.read(n).decode("utf-8", "ignore") for n in z.namelist() if n.endswith((".xml", ".rels")))
    if path.suffix.lower() in BINARY:
        return ""
    return path.read_bytes().decode("utf-8", "ignore")


def test_no_file_or_file_name_mentions_the_old_data_source():
    hits = []
    for path in files():
        rel = path.relative_to(ROOT).as_posix()
        if OLD in rel.lower() or OLD in text_of(path).lower():
            hits.append(rel)
    assert not hits, f"{OLD} is still mentioned in: {hits}"


def test_the_check_looks_inside_office_files(tmp_path):
    doc = tmp_path / "x.xlsx"
    with zipfile.ZipFile(doc, "w") as z:
        z.writestr("xl/sharedStrings.xml", f"<sst><si><t>from {OLD.title()} kit</t></si></sst>")
    assert OLD in text_of(doc).lower()
