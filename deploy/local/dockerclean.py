"""Remove containers together with every volume they used (CLAUDE.md: leave nothing behind).

`docker rm -f` alone leaves volumes behind: the anonymous one an image declares (Floci's data directory, Postgres,
the registry) and the named ones an emulator creates for RDS or ECR. Floci also creates a Docker network per VPC
that gets an EC2 instance. Shared by the AWS rehearsal (rehearse.py) and the test emulator (test_floci.py).
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Callable

Run = Callable[..., str]      # run("ps", "-aq", ...) -> stdout of `docker ...`, never raising


def created(ts: str) -> datetime:
    """Docker's RFC 3339 time with 0-9 fraction digits ("...:21Z", "...:21.1234567Z") -> a comparable datetime."""
    whole, _, frac = ts.rstrip("Z").partition(".")
    whole = whole.split("+")[0].replace(" ", "T")[:19]          # networks: "2026-12-17 15:24:09.52 +0000 UTC"
    frac = frac.split(" ")[0].split("+")[0]
    return datetime.fromisoformat(whole).replace(microsecond=int((frac[:6] or "0").ljust(6, "0")))


def remove_floci_networks(since: str | None, run: Run) -> list[str]:
    """The Docker networks Floci created (one per VPC an EC2 instance runs in) since `since` (our emulator's start;
    None = every Floci network). Docker refuses to remove a network still in use, so another emulator's live network
    stays. -> what could not be removed ("network <name>")."""
    ids = run("network", "ls", "-q", "--filter", "label=floci=true").split()
    rows = json.loads(run("network", "inspect", *ids) or "[]") if ids else []
    ours = [n["Name"] for n in rows if since is None or created(n["Created"]) >= created(since)]
    for name in ours:
        run("network", "rm", name)
    return [f"network {n}" for n in ours if run("network", "ls", "-q", "--filter", f"name=^{n}$")]


def exists(volume: str, run: Run) -> bool:
    return run("volume", "inspect", "--format", "{{.Name}}", volume) == volume


def remove_containers(names, run: Run) -> list[str]:
    """Remove the containers that exist and the volumes they used that no other container still uses.
    -> what could not be removed (container names, "volume <name>"); empty when everything is gone."""
    existing = [n for n in dict.fromkeys(names) if n and run("ps", "-aq", "--filter", f"name=^{n}$")]
    if not existing:
        return []
    volumes = {m["Name"] for c in json.loads(run("inspect", *existing) or "[]")
               for m in c.get("Mounts", []) if m.get("Type") == "volume" and m.get("Name")}
    run("rm", "-f", "-v", *existing)            # -v: the anonymous volumes go with them
    for v in sorted(volumes):
        if exists(v, run) and not run("ps", "-aq", "--filter", f"volume={v}"):
            run("volume", "rm", v)
    left = [n for n in existing if run("ps", "-aq", "--filter", f"name=^{n}$")]
    left += [f"volume {v}" for v in sorted(volumes)
             if exists(v, run) and not run("ps", "-aq", "--filter", f"volume={v}")]
    return left
