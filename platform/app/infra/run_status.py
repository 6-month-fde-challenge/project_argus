"""The status of a trained run: the single rule that acceptance, the registry, the scoring API and the platform apply.

  candidate   a measured run whose holdout acceptance said GO. The only status that can be switched on to decide
              live payments in production.
  rejected    a measured run whose holdout acceptance said NO-GO (a failed objective or memorisation test).
              It can still run in shadow for comparison.
  unverified  acceptance did not run or failed, or the run cannot be shown to be a measured one (see `measured`).
              Shadow only.
  test        a run of the test profile (smoke.yaml, `test_run: true`): tiny models, and the week-8 gate always
              lets the LLM-scorer branch run so every stage is exercised. Served only by a scoring API that itself
              runs the test profile; never in production.

A run is "measured" when its week-8 gate followed what it measured and what it serves matches that decision: the FP8
LLM scorer only on an LLM decision, XGBoost only on a HYBRID decision.
Light on purpose (json + pathlib only): the scoring API and the platform import it.
"""
from __future__ import annotations

import json
from pathlib import Path

STATUSES = ("candidate", "rejected", "unverified", "test")


def served_kind(run_dir: Path) -> str:
    """LLM when the run has the FP8 LLM scorer (what the registry registers and the API serves), else HYBRID."""
    return "LLM" if (Path(run_dir) / "scorer_student" / "fp8").exists() else "HYBRID"


def _json(path: Path) -> dict | None:
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def read_report(run_dir: Path) -> dict | None:
    return _json(Path(run_dir) / "report.json")


def is_test_run(report: dict | None) -> bool:
    """The run was made by the test profile (its saved config says `test_run: true`)."""
    return bool(((report or {}).get("config") or {}).get("test_run"))


def measured(run_dir: Path) -> tuple[bool, str | None, str | None]:
    """-> (measured, reason when not, the gate's measured decision)."""
    decision = _json(Path(run_dir) / "gate" / "decision.json")
    if decision is None:
        return False, "no week-8 gate decision (gate/decision.json)", None
    measured_decision = decision.get("decision")
    if decision.get("test_run"):
        return False, "the gate ran in the test profile", measured_decision
    if decision.get("mode", "auto") != "auto":  # written by an earlier build that could override the gate
        return False, f"the gate was overridden (mode: {decision.get('mode')})", measured_decision
    served = served_kind(run_dir)
    if measured_decision != served:
        return False, f"it serves the {served} scorer but the gate measured {measured_decision}", measured_decision
    return True, None, measured_decision


def status(run_dir: Path, report: dict | None = None) -> tuple[str, str | None]:
    """-> (status, why). `report` defaults to the run's report.json."""
    run_dir = Path(run_dir)
    report = report if report is not None else read_report(run_dir)
    if report is None:
        return "unverified", "report.json is missing or unreadable"
    if is_test_run(report):
        return "test", "a test-profile run (smoke): served only by a scoring API running the test profile"
    ok, why, _ = measured(run_dir)
    if not ok:
        return "unverified", why
    acceptance = (report.get("stages") or {}).get("acceptance")
    if not acceptance or acceptance.get("status") == "failed" or "verdict" not in acceptance:
        return "unverified", "holdout acceptance did not run or failed"
    if acceptance["verdict"] != "GO":
        return "rejected", "holdout acceptance: " + ", ".join(acceptance.get("failing") or ["NO-GO"])
    return "candidate", None


def activation_refusal(run_dir: Path, test_setup: bool) -> str | None:
    """Why this run may not be switched on to decide live payments, or None when it may.
    Production serves candidates only; a scoring API running the test profile also serves test runs."""
    state, why = status(run_dir)
    if state == "candidate" or (test_setup and state == "test"):
        return None
    if state == "test":
        return "it is a test-profile run; only a scoring API running the test profile (smoke) serves test runs"
    return f"its status is '{state}' ({why}); only a candidate (a measured run with GO on the holdout) can go live"


def shadow_refusal(run_dir: Path, test_setup: bool) -> str | None:
    """Shadow scoring never decides anything: any run may shadow, except a test run in production."""
    state, _ = status(run_dir)
    if state == "test" and not test_setup:
        return "it is a test-profile run; production never loads test runs, not even in shadow"
    return None
