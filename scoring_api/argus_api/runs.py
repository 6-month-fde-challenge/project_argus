"""Facts about a trained run that serving decisions depend on. Light to import (no torch), unlike deployments.

The status rule itself (candidate / rejected / unverified / test) lives in argus_ft.run_status, shared with training,
the registry and the platform.
"""
from __future__ import annotations

import json
from pathlib import Path

from argus_ft.run_status import activation_refusal, shadow_refusal, status


class ActivationRefused(Exception):
    """The run may not be loaded for this use (live, or shadow) by this scoring API (see argus_ft.run_status)."""


def run_status(run_dir: Path) -> tuple[str, str | None]:
    return status(Path(run_dir))


def check_activation(run_dir: Path, test_setup: bool) -> None:
    if why := activation_refusal(Path(run_dir), test_setup):
        raise ActivationRefused(f"run '{Path(run_dir).name}' cannot go live: {why}")


def check_shadow(run_dir: Path, test_setup: bool) -> None:
    if why := shadow_refusal(Path(run_dir), test_setup):
        raise ActivationRefused(f"run '{Path(run_dir).name}' cannot shadow: {why}")


def run_max_length(run_dir: Path, default: int) -> int:
    """The prompt token cap the run was trained and calibrated with (its report.json config): a serving profile with
    another cap would trim the history differently from training and shift the probabilities."""
    try:
        value = (json.loads((Path(run_dir) / "report.json").read_text()).get("config") or {}).get("max_length")
        return int(value) if value else default
    except (OSError, ValueError, TypeError):
        return default
