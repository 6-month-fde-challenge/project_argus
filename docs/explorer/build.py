"""Build the ARGUS Code Explorer's data: docs/explorer/spec.json -> docs/explorer/data.js.

    python docs/explorer/build.py           # rebuild data.js (after editing spec.json or moving code)
    python docs/explorer/build.py --check   # fail if data.js is stale, a code link is broken, or a file is missing

spec.json names code places by a search pattern, never by line number: the build finds each one's current line,
so the explorer's "open in VS Code" links follow the code as it moves. Every pattern must match exactly once.
Standard library only (runs in the deploy test image: deploy/tests/test_explorer.py).
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SPEC = HERE / "spec.json"
DATA = HERE / "data.js"

# what counts as code, and what is never listed (git-ignored or generated)
CODE = ("*.py", "*.sh", "*.tf", "*.tftpl", "*.ts", "*.tsx", "*.ps1", "*.yml", "*.yaml", "Dockerfile", "*.json",
        "*.conf", "*.ini", "*.js", "*.html", "*.css")
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", "outputs", "data", ".hf_cache", "dist",
             ".venv", "venv", ".terraform", ".build", ".claude", "architecture", "explorer"}
SKIP_FILES = {".terraform.lock.hcl"}


def line_of(path: str, pattern: str) -> int:
    text = (ROOT / path).read_text(encoding="utf-8")
    hits = [m.start() for m in re.finditer(pattern, text, flags=re.M)]
    if len(hits) != 1:
        raise ValueError(f"{path}: pattern {pattern!r} matches {len(hits)} times (needs exactly 1)")
    return text.count("\n", 0, hits[0]) + 1


def build(spec: dict) -> tuple[dict, list[str]]:
    """The explorer's data with every pattern resolved to a line, and the problems found on the way."""
    problems: list[str] = []

    def resolve(path: str, pattern: str | None) -> int | None:
        if not pattern:
            return None
        try:
            return line_of(path, pattern)
        except (OSError, ValueError) as e:
            problems.append(str(e))
            return None

    out = {k: spec[k] for k in ("title", "repo", "zones", "externals", "edges")}
    out["parts"] = []
    for part in spec["parts"]:
        p = {k: v for k, v in part.items() if k not in ("groups", "entries")}
        p["entries"] = [{"label": l, "path": f, "line": resolve(f, pat)} for l, f, pat in part["entries"]]
        p["groups"] = []
        for g in part["groups"]:
            files = []
            for item in g["files"]:
                path, purpose = item[0], item[1]
                glob = any(c in path for c in "*?[") or path.endswith("/")
                if not glob and not (ROOT / path).exists():
                    problems.append(f"{path}: listed in spec.json but does not exist")
                fns = [{"label": l, "line": resolve(path, pat)} for l, pat in (item[2] if len(item) > 2 else [])]
                files.append({"path": path, "purpose": purpose, "glob": glob, "fns": fns})
            p["groups"].append({"name": g["name"], "summary": g["summary"], "files": files})
        out["parts"].append(p)
    out["flows"] = []
    for fl in spec["flows"]:
        steps = [{"from": a, "to": b, "title": t, "detail": d, "path": f, "line": resolve(f, pat)}
                 for a, b, t, d, f, pat in fl["steps"]]
        actors = [{"id": i, "name": n} for i, n in fl["actors"]]
        ids = {a["id"] for a in actors}
        problems += [f"flow {fl['id']}: step actor {s['from']}/{s['to']} is not declared"
                     for s in steps if s["from"] not in ids or s["to"] not in ids]
        out["flows"].append({"id": fl["id"], "title": fl["title"], "trigger": fl["trigger"], "actors": actors,
                             "steps": steps})
    return out, problems


def code_files() -> list[str]:
    """Every code file of the repository. Skipped folders are never entered: a model cache written by a container
    (training/.hf_cache) holds links this OS may not even be able to stat."""
    found = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name in SKIP_FILES or not any(fnmatch.fnmatch(name, pattern) for pattern in CODE):
                continue
            path = Path(folder) / name
            if os.path.isfile(path):                 # False (never an error) for a broken link
                found.append(path.relative_to(ROOT).as_posix())
    return sorted(found)


def listed(spec: dict) -> list[str]:
    return [item[0] for part in spec["parts"] for g in part["groups"] for item in g["files"]]


def uncovered(spec: dict) -> list[str]:
    names = listed(spec)

    def covered(path: str) -> bool:
        return any(path == n or (n.endswith("/") and path.startswith(n))
                   or (any(c in n for c in "*?[") and fnmatch.fnmatch(path, n)) for n in names)
    return [f for f in code_files() if not covered(f)]


def render(data: dict) -> str:
    body = json.dumps(data, ensure_ascii=False, indent=1)
    return ("// Generated by docs/explorer/build.py from spec.json: edit spec.json, then run the build.\n"
            f"window.ARGUS_CODEMAP = {body};\n")


def main(argv: list[str]) -> int:
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    data, problems = build(spec)
    problems += [f"{f}: a code file the explorer does not list (add it to spec.json)" for f in uncovered(spec)]
    text = render(data)
    if "--check" in argv:
        if not DATA.exists() or DATA.read_text(encoding="utf-8") != text:
            problems.append("docs/explorer/data.js is out of date: run python docs/explorer/build.py")
    elif not problems:
        DATA.write_text(text, encoding="utf-8", newline="\n")
        n = sum(len(g["files"]) for p in data["parts"] for g in p["groups"])
        print(f"data.js written: {len(data['parts'])} parts, {n} files, {len(data['flows'])} flows")
    for p in problems:
        print("PROBLEM", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
