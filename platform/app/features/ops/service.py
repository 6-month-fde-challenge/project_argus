"""Operations use cases: what the page can run (with sensible defaults), and queueing one action with its approval.

Validation and the exact command come from the repository's catalogue through infra.ops_queue.OpsQueue (the same
code the agent runs); this service adds the governance: approval in production mode and the change log.
"""
from __future__ import annotations

import json
import time

from ...core.container import Container
from ...core.governance import Approval, check_approval, serving_mode


HS_ACTIONS = ("pipeline", "hs_")   # operations that drive (and at the end delete) the Hyperstack VM of this machine


def hyperstack_vm(c: Container) -> dict | None:
    """The Hyperstack VM this machine created and has not deleted (hs.py state file), with whether an operation is
    driving it now. A VM nothing drives bills until deleted: the UI warns (backlog: laptop VM clean-up)."""
    path = c.settings.outputs_dir / "_deploy" / "hyperstack_vm.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or not state.get("id"):
        return None
    driven = any(str(a.get("action", "")).startswith(HS_ACTIONS) for a in c.ops.active())
    created = state.get("created")
    hours = round((time.time() - float(created)) / 3600, 1) if isinstance(created, (int, float)) else None
    return {k: state.get(k) for k in ("id", "name", "ip", "profile", "run", "flavor")} | {
        "hours_up": hours, "driven": driven}


class OpsService:
    def __init__(self, c: Container):
        self.c = c

    async def catalog(self) -> dict:
        actions = self.c.ops.actions()
        mode = await serving_mode(self.c)
        env = self.c.env.values() if self.c.env.exists() else {}
        defaults = {  # what the forms start with: the live state first, then .env
            "run": mode.get("active_run") or env.get("RUN_NAME"),
            "config": env.get("SCORING_CONFIG") or mode["configured"]["config"],
            "profile": env.get("ARGUS_PROFILE"),
        }
        listed = [{"name": name, "label": a["label"], "group": a["group"], "description": a["description"],
                   "params": a["params"], "linux": a.get("linux") is not None, "windows": a.get("windows") is not None,
                   "approval_needed": a.get("approval") == "production" and mode["production"],
                   "timeout_min": a.get("timeout_min")} for name, a in actions.items()]
        return {"actions": listed, "agent": self.c.ops.agent(), "serving": mode, "defaults": defaults,
                "runs": self.c.runs.names(), "profiles": self.c.profiles.names(),
                "hyperstack_vm": hyperstack_vm(self.c)}

    async def submit(self, action: str, params: dict, approval: Approval | None) -> dict:
        spec = self.c.ops.actions().get(action) or {}
        params = dict(params or {})
        types = {name: p.get("type") for name, p in (spec.get("params") or {}).items()}
        prof = next((k for k, t in types.items() if t == "vm_profile"), None)
        for k, t in types.items():   # a Hyperstack run bills per minute: unknown setting keys are refused up front
            if (t == "overrides" and prof and isinstance(params.get(k), list)   # an unknown profile: the catalogue says so
                    and (params.get(prof) == "prod" or params.get(prof) in self.c.profiles.names())):
                params[k] = self.c.profiles.check_run_overrides(str(params[prof]), params[k])
        mode = await serving_mode(self.c)
        who = check_approval(approval, spec.get("approval") == "production" and mode["production"],
                             spec.get("label", action))
        record = self.c.ops.submit(action, params, {"origin": "operations", **who})
        self.c.changes.add("operation", f"queued {record['label']}", {"action": record["id"], "params": record["params"]}, who)
        return record

    def cancel(self, rid: str) -> dict:
        record = self.c.ops.cancel(rid)
        self.c.changes.add("operation", f"cancel requested: {record['label']}", {"action": rid})
        return record
