"""Pipeline configuration: one YAML file, dotted --set overrides (e.g. sft_scorer.epochs=2).

Layers, later wins: base.yaml <- the profile (`extends`) <- the GPU file named by `gpu` (configs/gpu/<name>.yaml)
<- --set overrides. Training settings (base.yaml) and machine sizes (gpu/*.yaml) are kept apart: a GPU file sets
only per-device batch sizes and loader workers (GPU_KEYS), and each stage states the batch the optimizer sees
(`effective_batch`), so grad_accum = effective_batch / batch_size is derived here. A smaller GPU then changes how
many micro-batches make one step, never what the model learns from (argus_prod_l40 halved its batches by hand and the
7B pilot pairs did not learn). `gpu: auto` is resolved on the training machine (gpu_for_memory, pipeline.main).
"""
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


GPU_DIR = Path(__file__).resolve().parents[1] / "configs" / "gpu"
# The only settings a GPU file may change: what fits in the device's memory, never what is learned.
GPU_KEYS = {"eval": {"batch_size"}, "efficiency": {"dataloader_workers"},
            **{stage: {"batch_size"} for stage in ("pilot", "cpt", "sft_scorer", "sft_explainer", "dpo",
                                                   "distill_scorer", "distill_explainer")}}


def gpu_names(gpu_dir: Path = GPU_DIR) -> list[str]:
    return sorted(p.stem for p in gpu_dir.glob("*.yaml"))


def read_gpu(name: str, gpu_dir: Path = GPU_DIR) -> dict:
    """configs/gpu/<name>.yaml, checked against GPU_KEYS."""
    path = gpu_dir / f"{name}.yaml"
    if not path.is_file():
        raise ValueError(f"gpu '{name}': no configs/gpu/{name}.yaml (known: {', '.join(gpu_names(gpu_dir))}, or auto)")
    raw = yaml.safe_load(path.read_text()) or {}
    bad = [f"{section}.{key}" for section, keys in raw.items()
           for key in (keys if isinstance(keys, dict) else {"(whole section)": 0})
           if key not in GPU_KEYS.get(section, set())]
    if bad:
        raise ValueError(f"configs/gpu/{name}.yaml may set only per-device sizes, not: {', '.join(bad)}")
    return raw


def gpu_for_memory(total_bytes: int, gpu_dir: Path = GPU_DIR) -> str:
    """The GPU file for a device of `total_bytes`: the largest <N>gb file the device holds (10% slack: an "80 GB"
    card reports a little less). A device smaller than every file fails: add a file for it."""
    sizes = sorted((int(n[:-2]), n) for n in gpu_names(gpu_dir) if n.endswith("gb") and n[:-2].isdigit())
    fits = [name for gb, name in sizes if gb * 0.9e9 <= total_bytes]
    if not fits:
        raise ValueError(f"no GPU file fits a {total_bytes / 1e9:.0f} GB device: add configs/gpu/<N>gb.yaml "
                         f"(known: {', '.join(n for _, n in sizes)})")
    return fits[-1]


def derive_grad_accum(raw: dict) -> None:
    """Every section with `effective_batch` gets grad_accum = effective_batch / batch_size (whole numbers only)."""
    for name, section in raw.items():
        if not isinstance(section, dict) or "effective_batch" not in section:
            continue
        if "grad_accum" in section:
            raise ValueError(f"{name}.grad_accum: set {name}.effective_batch instead "
                             f"(grad_accum = effective_batch / batch_size follows from it)")
        eff, batch = int(section["effective_batch"]), int(section["batch_size"])
        if eff < batch or eff % batch:
            raise ValueError(f"{name}: effective_batch {eff} is not a whole multiple of batch_size {batch}")
        section["grad_accum"] = eff // batch


def _parse(overrides: list[str] | None) -> dict:
    out: dict = {}
    for item in overrides or []:
        key, value = item.split("=", 1)
        *parents, leaf = key.split(".")
        node = out
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = yaml.safe_load(value)
    return out


def load_config(path: str | Path, overrides: list[str] | None = None) -> Config:
    raw, over = _read(Path(path)), _parse(overrides)
    gpu = over.get("gpu", raw.get("gpu"))
    if gpu and gpu != "auto":
        raw = _deep_merge(raw, read_gpu(str(gpu)))
    raw = _deep_merge(raw, over)
    if problems := removed_keys(raw):
        raise ValueError(f"{path}: these settings were removed -\n  " + "\n  ".join(problems))
    derive_grad_accum(raw)
    return Config(raw)
