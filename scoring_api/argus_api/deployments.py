"""Model deployments (LLD 4.4 rollback): scorers of trained runs, loaded on demand and kept warm.

Only a `candidate` run (argus_ft.run_status: measured, GO on the holdout) can be activated in production; a scoring
API running the test profile (`test_run: true`) also activates test runs. The last `capacity` loaded scorers stay in
memory (LRU), so a rollback to the previous run is instant. A shadow run (MLOPS-06) is designated by an admin, shares
that cache and never evicts the active scorer; scoring with it never loads anything. Any measured run may shadow
(it never decides); production never loads a test run.

Before a run is loaded its bundle is checked (TR-DEP-03, MLOPS-06): bundle.json must list every file with the
checksum acceptance judged, and the run's features must come from the same feature library version this service
computes live (argus_features.FEATURE_VERSION) - otherwise the model would see features it was not trained on.
"""
from __future__ import annotations

import gc
import json
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from argus_features import FEATURE_VERSION
from argus_ft.bundle import verify_bundle

from .runs import ActivationRefused, check_activation, check_shadow, run_max_length, run_status
from .scorer import Scorer
from .vllm_scorer import VllmClassifier

RESERVED = {"mlruns", "_platform", "_scoring"}


class Deployments:
    def __init__(self, outputs_dir: Path, max_length: int, warmup: Callable[[Scorer], None], capacity: int = 2,
                 test_setup: bool = False, vllm: dict | None = None):
        self.outputs_dir, self.max_length, self.warmup, self.capacity = outputs_dir, max_length, warmup, capacity
        self.test_setup = test_setup  # True only when this API runs the test profile (smoke): it also serves test runs
        # {"url", "run", "window_ms", "max_batch", "timeout_s"}: the run whose FP8 scorer the vLLM container serves
        self.vllm = vllm if vllm and vllm.get("url") and vllm.get("run") else None
        self.remote: VllmClassifier | None = None
        self._loaded: OrderedDict[str, Scorer] = OrderedDict()
        self.active: str | None = None
        self.shadow_run: str | None = None
        self._lock = threading.Lock()

    @staticmethod
    def _kind(run_dir: Path) -> str | None:
        if not (run_dir / "pilot" / "selected.json").exists():
            return None
        if (run_dir / "scorer_student" / "fp8").exists() and (run_dir / "calibration" / "scorer_student_fp8.json").exists():
            return "llm"
        if (run_dir / "xgboost" / "model.json").exists() and (run_dir / "calibration" / "xgboost.json").exists():
            return "xgboost"
        return None

    def available(self) -> list[dict]:
        if not self.outputs_dir.exists():
            return []
        out = []
        for d in sorted(self.outputs_dir.iterdir()):
            if d.is_dir() and d.name not in RESERVED and (kind := self._kind(d)):
                state, why = run_status(d)
                out.append({"run": d.name, "scorer": kind, "loaded": d.name in self._loaded, "active": d.name == self.active,
                            "shadow": d.name == self.shadow_run, "status": state, "status_reason": why})
        return out

    def _evict_for_one_more(self) -> None:
        """Free a slot BEFORE loading another scorer (never more than `capacity` on the GPU), evicting the least
        recently used one that is not live right now. Call with the lock held."""
        while len(self._loaded) >= self.capacity:
            victim = next((r for r in self._loaded if r != self.active), None)
            if victim is None:  # only the live scorer is loaded (capacity 1): it stays until the switch
                return
            del self._loaded[victim]
            if victim == self.shadow_run:
                self.shadow_run = None  # its shadow slot was needed: shadowing stops
            gc.collect()
            try:
                import torch
                torch.cuda.empty_cache()
            except Exception:  # noqa: BLE001 - CPU-only environments
                pass

    def _known(self, run: str) -> None:
        """KeyError (404) for a name that is not a servable run folder, before any status check."""
        run_dir = self.outputs_dir / run
        if run in RESERVED or "/" in run or "\\" in run or not run_dir.is_dir() or self._kind(run_dir) is None:
            raise KeyError(run)

    def _check_bundle(self, run: str) -> None:
        """ActivationRefused unless the run's files are exactly those acceptance judged, and its features match ours.
        Skipped for a scorer already loaded (it was checked then): a rollback stays instant."""
        if run in self._loaded:
            return
        run_dir = self.outputs_dir / run
        if problems := verify_bundle(run_dir):
            more = f" (+{len(problems) - 3} more)" if len(problems) > 3 else ""
            raise ActivationRefused(f"run '{run}' failed the bundle check: {'; '.join(problems[:3])}{more}")
        try:
            version = json.loads((run_dir / "bundle.json").read_text()).get("feature_version")
        except (OSError, ValueError):
            version = None
        if version != FEATURE_VERSION:
            raise ActivationRefused(f"run '{run}' was trained on features {version or 'of an unknown version'}; this "
                                    f"service computes {FEATURE_VERSION}: retrain it with the current code")

    def _load(self, run: str) -> Scorer:
        """Load (or reuse) a run's scorer; call with the lock held. The live scorer is never evicted here, so the
        service always has a model until `activate` swaps to the new one in a single assignment."""
        run_dir = self.outputs_dir / run
        if run in RESERVED or not run_dir.is_dir() or self._kind(run_dir) is None:
            raise KeyError(run)
        if run not in self._loaded:
            self._evict_for_one_more()
            remote = self._remote_for(run, run_dir)
            scorer = Scorer(run_dir, run_max_length(run_dir, self.max_length), remote)
            try:
                self.warmup(scorer)
            except Exception:  # noqa: BLE001 - vLLM may still be starting: requests get 503 (fail-open) until it is up
                if remote is None:
                    raise
            self._loaded[run] = scorer
        self._loaded.move_to_end(run)
        return self._loaded[run]

    def _remote_for(self, run: str, run_dir: Path) -> VllmClassifier | None:
        """The batched vLLM client when vLLM serves this run's FP8 scorer (one client, reused); else None."""
        if not self.vllm or run != self.vllm["run"] or self._kind(run_dir) != "llm":
            return None
        if self.remote is None:
            from argus_ft import data as D
            self.remote = VllmClassifier(self.vllm["url"], run, D.NUM_HEADS, float(self.vllm.get("window_ms", 10)),
                                         int(self.vllm.get("max_batch", 64)), float(self.vllm.get("timeout_s", 0.2)))
        return self.remote

    def activate(self, run: str) -> Scorer:
        self._known(run)
        check_activation(self.outputs_dir / run, self.test_setup)
        with self._lock:
            self._check_bundle(run)
            scorer = self._load(run)
            self.active = run  # one assignment: requests see either the old scorer or the new one, never none
            if self.shadow_run == run:
                self.shadow_run = None  # the shadow was promoted
            while len(self._loaded) > self.capacity:  # capacity 1: the previous live scorer goes only now
                del self._loaded[next(r for r in self._loaded if r != run)]
            return scorer

    def set_shadow(self, run: str | None) -> Scorer | None:
        """Admin: load a run as the shadow (MLOPS-06) - kept warm next to the active scorer, never made active and
        never evicting it; None turns shadow scoring off."""
        with self._lock:
            if run is None:
                self.shadow_run = None
                return None
            if run == self.active:
                raise ValueError("the active run cannot shadow itself")
            self._known(run)
            check_shadow(self.outputs_dir / run, self.test_setup)
            self._check_bundle(run)
            scorer = self._load(run)
            self.shadow_run = run
            return scorer

    def shadow_scorer(self, run: str) -> Scorer | None:
        """The designated shadow scorer if `run` is it - never loads anything (the scoring path stays lock-free)."""
        return self._loaded.get(run) if run == self.shadow_run else None

    @property
    def scorer(self) -> Scorer | None:
        return self._loaded.get(self.active) if self.active else None
