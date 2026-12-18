r"""Which stages of the ladder run, in what order, and which may run at once on separate GPUs (pipeline.py uses it).

Dependencies follow the files each stage reads (stages/*.py); every stage not listed waits for the stage before it:
    cpt --> sft_scorer --> distill_scorer --------------\
     \--> sft_explainer --> dpo --> distill_explainer ---> quantize --> memorisation --> calibrate --> ...
With one GPU (or `gpus: 1`) the ladder runs one stage at a time in its listed order, exactly as before. With N GPUs a
ready stage starts on a free GPU, so the scorer branch (sft_scorer, distill_scorer) runs next to the explainer branch
(sft_explainer, dpo, distill_explainer). A stage that fails stops new starts; stages already running finish, so their
work is kept for `--resume`.

Resume (`--resume`): stages that report.json records as "ok" are not run again, and the stages the week-8 gate skipped
(HYBRID) stay skipped. Each stage writes its outputs to its own folder, so a finished stage's work is reused as is.
Standard library only: tested without a GPU.
"""
from __future__ import annotations

import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Callable

# stage -> the stages whose outputs it reads (when they are part of the run); others: the stage listed before it
DEPENDS: dict[str, tuple[str, ...]] = {
    "sft_explainer": ("cpt",),                            # the CPT model only (ctx.teacher_base)
    "dpo": ("sft_explainer",),                            # explainer/sft_adapter, the SFT validation in report.json
    "distill_scorer": ("sft_scorer",),                    # the teacher's soft targets (preds/teacher_distill_train)
    "distill_explainer": ("dpo",),                        # explainer/merged (the kept DPO or SFT explainer)
    "quantize": ("distill_scorer", "distill_explainer"),  # both students
}


def depends_on(name: str, stages: list[str]) -> list[str]:
    """The stages of this run that must finish before `name` starts."""
    if name in DEPENDS:
        return [d for d in DEPENDS[name] if d in stages]
    i = stages.index(name)
    return [stages[i - 1]] if i else []


def gpu_slots(setting, visible: int) -> int:
    """How many stages may run at once: `gpus: auto` = every visible GPU; a number = at most that many (and never
    more than are visible). No GPU (tests, CPU): 1."""
    if visible < 1:
        return 1
    if setting in (None, "", "auto"):
        return visible
    try:
        n = int(setting)
    except (TypeError, ValueError) as e:
        raise ValueError(f"gpus: auto or a whole number, not {setting!r}") from e
    if n < 1:
        raise ValueError("gpus: at least 1")
    return min(n, visible)


def resume_state(report: dict, stages: list[str]) -> tuple[set[str], set[str]]:
    """-> (stages finished in an earlier attempt, stages the gate skipped) according to report.json."""
    recorded = report.get("stages") or {}
    done = {s for s in stages if (recorded.get(s) or {}).get("status") == "ok"}
    skipped: set[str] = set()
    for s in done:
        skipped |= set((recorded.get(s) or {}).get("skip_stages") or [])
    return done - skipped, skipped & set(stages)


def run_ladder(stages: list[str], slots: int, run_one: Callable[[str, int | None], dict],
               on_start: Callable[[str, int | None], None], on_end: Callable[[str, dict], set[str]],
               on_skip: Callable[[str], None], done: set[str] | None = None,
               skipped: set[str] | None = None) -> str | None:
    """Run every stage of `stages` not in done/skipped, each as soon as its dependencies are done and a slot is free.
    run_one(stage, gpu) blocks until the stage ends and returns its result ({"status": "ok" | "failed", ...});
    gpu is the GPU index for it, or None with one slot (the stage then sees every GPU, as before). on_end(stage,
    result) runs in this thread (the only writer of report.json) and returns stages to skip from now on (the gate's
    HYBRID branch). -> the first failed stage, or None."""
    done, skipped = set(done or ()), set(skipped or ())
    pending = [s for s in stages if s not in done and s not in skipped]
    free = list(range(slots))
    running: dict[Future, tuple[str, int]] = {}
    failed: str | None = None
    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=max(1, slots)) as pool:
        while pending or running:
            # skipped stages count as done for the stages after them (in listed order, so events stay ordered)
            for s in [s for s in pending if s in skipped]:
                pending.remove(s)
                on_skip(s)
            while failed is None and free:
                ready = next((s for s in pending if all(d in done or d in skipped for d in depends_on(s, stages))), None)
                if ready is None:
                    break
                pending.remove(ready)
                gpu = free.pop(0)
                on_start(ready, gpu if slots > 1 else None)
                running[pool.submit(run_one, ready, gpu if slots > 1 else None)] = (ready, gpu)
            if not running:
                break  # failed, or nothing can start (a dependency failed / was never run)
            finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for fut in finished:
                name, gpu = running.pop(fut)
                free.append(gpu)
                free.sort()
                try:
                    result = fut.result()
                except Exception as e:  # noqa: BLE001 - run_one itself broke: recorded like a failed stage
                    result = {"status": "failed", "error": repr(e)}
                with lock:
                    skipped |= set(on_end(name, result) or ())
                if result.get("status") == "ok":
                    done.add(name)
                elif failed is None:
                    failed = name
    if failed is None and pending:  # cannot happen with depends_on (every dependency is a stage of the run)
        raise RuntimeError(f"stages that could not start: {pending}")
    return failed
