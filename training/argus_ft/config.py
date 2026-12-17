"""Pipeline configuration: one YAML file, dotted --set overrides (e.g. sft_scorer.epochs=2)."""
from __future__ import annotations

from pathlib import Path

import yaml


class Config(dict):
    """dict with attribute access for nested sections: cfg.sft_scorer.lr"""

    def __getattr__(self, name):
        try:
            value = self[name]
        except KeyError as e:
            raise AttributeError(f"config has no key '{name}'") from e
        return Config(value) if isinstance(value, dict) else value


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _read(path: Path) -> dict:
    """A profile can `extends: base.yaml` and override only what differs for its environment."""
    raw = yaml.safe_load(path.read_text()) or {}
    parent = raw.pop("extends", None)
    return _deep_merge(_read(path.parent / parent), raw) if parent else raw


# Keys an earlier build accepted: a profile (or --set) that still uses one fails loudly instead of being ignored.
REMOVED_KEYS = {
    "reuse_from": "a run no longer borrows another run's artefacts: run the whole ladder (or --stages) in one folder",
    "gate.mode": "the week-8 gate always follows its measurement; the test profile (test_run: true) runs every stage",
    "api.allow_forced_runs": "production serves candidate runs only; a scoring API on the test profile serves test runs",
    "api.token": "set ARGUS_SCORING_TOKEN in .env (required; never in a profile)",
    "api.admin_token": "set ARGUS_SCORING_ADMIN_TOKEN in .env (required; never in a profile)",
}


def _has(raw: dict, dotted: str) -> bool:
    node = raw
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def removed_keys(raw: dict) -> list[str]:
    """'key: why' for every removed key the (merged) profile still sets."""
    return [f"{key}: {why}" for key, why in REMOVED_KEYS.items() if _has(raw, key)]


def load_config(path: str | Path, overrides: list[str] | None = None) -> Config:
    raw = _read(Path(path))
    for item in overrides or []:
        key, value = item.split("=", 1)
        *parents, leaf = key.split(".")
        node = raw
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = yaml.safe_load(value)
    if problems := removed_keys(raw):
        raise ValueError(f"{path}: these settings were removed -\n  " + "\n  ".join(problems))
    return Config(raw)
