"""Run the ARGUS-LM model ladder end to end (the stage order is defined in stages/__init__.py).

  python -m argus_ft.pipeline --config configs/prod.yaml                        # production run (any GPU >= 48 GB)
  python -m argus_ft.pipeline --config configs/smoke.yaml                            # test profile: tiny, every stage
  python -m argus_ft.pipeline --config configs/prod.yaml --stages quantize,calibrate,acceptance,registry
  python -m argus_ft.pipeline --config configs/prod.yaml --set dpo.max_pairs=200
  python -m argus_ft.pipeline --config configs/prod.yaml --resume               # continue a failed run

Steps: 0) prepare the dataset (argus_sample_data -> data/raw + data/db) -> 1..8) run each stage -> write
outputs/<run_name>/report.json after every stage, so a partial run still leaves a full record of what finished.

Each stage runs in its own fresh process. Stages share state only through files in outputs/<run_name>/, and
a fresh process guarantees that (a) library patches made by one stage (e.g. Liger replacing model layer
classes) cannot leak into the next, (b) all GPU memory is returned between stages, and (c) a hard crash in a
stage is recorded instead of taking the runner down.

Resume (--resume): the stages report.json records as finished ("ok") are not run again; the run continues from its
first unfinished stage with the overrides it was started with (recorded in report.json; new --set values are applied
after them). Training stages keep their best weights in memory, so a stage that failed half way starts again.
Several GPUs (`gpus: auto` in base.yaml): independent stages run at once, one per GPU (argus_ft/schedule.py).
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import queue
import time
import traceback
from pathlib import Path

import torch
from transformers import set_seed

from .config import gpu_for_memory, load_config
from .context import Ctx
from .events import EventLog
from .runs import drop_llm_scorer
from .schedule import gpu_slots, resume_state, run_ladder
from .stages import LADDER
from .dataset import fetch_tables, have_dataset, sync


def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="ARGUS-LM training ladder")
    ap.add_argument("--config", required=True, help="profile YAML, e.g. configs/prod.yaml")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="override, e.g. dpo.max_pairs=200")
    ap.add_argument("--stages", help=f"comma-separated subset of: {','.join(LADDER)}")
    ap.add_argument("--no-sync", action="store_true", help="skip the dataset step (done once anyway)")
    ap.add_argument("--resume", action="store_true",
                    help="continue the run in outputs/<run_name>: skip the stages report.json records as finished")
    return ap.parse_args(argv)


def _stage_worker(config: str, overrides: list[str], name: str, results, gpu: int | None = None) -> None:
    """Body of the per-stage process: rebuild the config and context, run the stage, send back its metrics."""
    if gpu is not None:  # several stages at once: this one sees only its GPU (set before CUDA starts in this process)
        os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu)
    cfg = load_config(config, overrides)
    set_seed(cfg.seed)
    # On Windows the driver silently spills past VRAM into system RAM (20x slower); cap PyTorch so it OOMs instead.
    torch.cuda.set_per_process_memory_fraction(cfg.gpu_memory_fraction)
    ctx = Ctx(cfg)
    ctx.events.stage = name  # every event this process writes is tagged with its stage
    try:
        metrics, status = LADDER[name](ctx), "ok"
    except Exception:
        metrics, status = {"error": traceback.format_exc()}, "failed"
    # the runner's own keys last: a stage's metrics can never overwrite its outcome (ok / failed)
    results.put({**metrics, "status": status, "peak_gpu_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2)})


def write_report_md(run_dir) -> None:
    """Readable report next to report.json after every run (best effort: never fails the run)."""
    try:
        from .compare import run_report
        (run_dir / "report.md").write_text(run_report(run_dir), encoding="utf-8")
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def write_report(path, report: dict) -> None:
    """report.json replaced in one step: a stage reading it (DPO reads the SFT result) never sees half a file."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(report, indent=2))
    os.replace(tmp, path)


def run_stage(name: str, config: str, overrides: list[str], gpu: int | None = None) -> dict:
    """Run one stage in a fresh process; adds status and duration, and records hard crashes."""
    start = time.time()
    spawn = mp.get_context("spawn")  # fresh interpreter: no CUDA context or library patches inherited
    results = spawn.Queue()
    proc = spawn.Process(target=_stage_worker, args=(config, overrides, name, results, gpu))
    proc.start()
    result = None
    while result is None and (proc.is_alive() or not results.empty()):  # read before join: no pipe deadlock
        try:
            result = results.get(timeout=5)
        except queue.Empty:
            pass
    proc.join()
    result = result or {"status": "failed", "error": f"stage process exited with code {proc.exitcode} before reporting"}
    return {"minutes": round((time.time() - start) / 60, 2), **({"gpu": gpu} if gpu is not None else {}), **result}


def effective_overrides(report: dict, new: list[str], resume: bool) -> list[str]:
    """The overrides a run trains with: on --resume the ones it was started with first, then any new ones. A recorded
    `gpu=` is not carried over: the sizes belong to the machine, and a resumed run may be on another GPU."""
    if not resume:
        return list(new)
    before = [o for o in (report.get("overrides") or []) if isinstance(o, str) and not o.startswith("gpu=")]
    return before + [o for o in new if o not in before]


def auto_gpu() -> str:
    """`gpu: auto` -> the GPU file for device 0's memory (argus_ft.config.gpu_for_memory)."""
    if not torch.cuda.is_available():
        raise SystemExit("gpu: auto needs a GPU to size the batches: run on the training machine or --set gpu=<N>gb")
    name = gpu_for_memory(torch.cuda.get_device_properties(0).total_memory)
    print(f"gpu: auto -> configs/gpu/{name}.yaml ({torch.cuda.get_device_name(0)})")
    return name


def main(argv=None) -> None:
    args = parse_args(argv)
    cfg = load_config(args.config, args.set)
    report_path = Path(cfg.output_dir) / cfg.run_name / "report.json"   # nothing created yet (Ctx makes the folder)
    previous = json.loads(report_path.read_text()) if report_path.exists() else {"stages": {}}
    if args.resume:
        if not previous.get("stages"):
            raise SystemExit(f"--resume: {report_path} records no finished stage: start the run without --resume")
        args.set = effective_overrides(previous, args.set, True)
        cfg = load_config(args.config, args.set)
    if cfg.get("gpu") == "auto":   # the per-device sizes for this machine's GPU (configs/gpu/<N>gb.yaml)
        args.set = [*args.set, f"gpu={auto_gpu()}"]   # an override: every stage process loads the same sizes
        cfg = load_config(args.config, args.set)
    stages = args.stages.split(",") if args.stages else list(cfg.stages)
    if unknown := set(stages) - set(LADDER):
        raise SystemExit(f"unknown stages: {sorted(unknown)}")

    ctx = Ctx(cfg)
    gpus = torch.cuda.device_count() if torch.cuda.is_available() else 0
    slots = gpu_slots(cfg.get("gpus", "auto"), gpus)
    gpu = torch.cuda.get_device_name(0) if gpus else "none"
    kind = "TEST profile: every stage runs, the run is tagged 'test' and never served in production" \
        if cfg.get("test_run") else "production: the week-8 gate decides the branch"
    print(f"=== ARGUS ladder | run={cfg.run_name} | profile={args.config} | gpu={gpu}"
          f"{f' x{gpus}, {slots} stages at once' if slots > 1 else ''}\n    {kind}")
    print(f"    {' -> '.join(stages)}")

    report = previous
    report.update({"profile": args.config, "overrides": args.set, "gpu": gpu, "config": cfg})
    done, skipped = resume_state(report, stages) if args.resume else (set(), set())
    if args.resume:
        todo = [s for s in stages if s not in done and s not in skipped]
        print(f"    resume: {len(done)} stages finished earlier; from here: {' -> '.join(todo) or 'nothing left'}")
        if args.set:
            print(f"    overrides: {' '.join(args.set)}")

    # 0) data: the training files and the feature / label table snapshots, from argus_sample_data
    t0 = time.time() - 60 * float(report.get("total_minutes") or 0) * bool(args.resume)
    if args.no_sync and not have_dataset(cfg.data_dir, cfg.db_dir):
        print("    no prepared dataset yet (a fresh machine): preparing it once despite --no-sync")
    if not args.no_sync or not have_dataset(cfg.data_dir, cfg.db_dir):
        sync(cfg.data_dir)
        fetch_tables(cfg.db_dir)

    # 1..8) the ladder
    events = EventLog(ctx.run_dir)  # run / stage boundaries for the platform UI (stages add steps + progress)
    events.emit("run_start", run_name=cfg.run_name, profile=args.config, stages=stages, overrides=args.set,
                resumed=sorted(done) if args.resume else None, gpus=slots)
    # stages finished in an earlier attempt: run_start.resumed lists them (the platform keeps them as finished)
    position = {s: i for i, s in enumerate(stages, 1)}

    def on_start(name: str, gpu_index: int | None) -> None:
        where = f" (GPU {gpu_index})" if gpu_index is not None else ""
        print(f"\n=== [{position[name]}/{len(stages)}] {name}{where}", flush=True)
        events.emit("stage_start", stage=name, index=position[name], total=len(stages),
                    **({"gpu": gpu_index} if gpu_index is not None else {}))

    def on_skip(name: str) -> None:
        print(f"\n=== [{position[name]}/{len(stages)}] {name}: skipped by the week-8 gate (HYBRID)")
        events.emit("stage_skipped", stage=name, reason="the week-8 gate took the HYBRID branch")

    def on_end(name: str, result: dict) -> set[str]:
        report["stages"][name] = result
        events.emit("stage_end", stage=name, status=result["status"], minutes=result.get("minutes"),
                    peak_gpu_gb=result.get("peak_gpu_gb"), error=(result.get("error") or "")[-2000:] or None)
        skip = set(result.get("skip_stages") or [])
        if skip:  # HYBRID: no stale LLM scorer may survive in this folder or its report
            for stale in skip:
                report["stages"].pop(stale, None)
            if removed := drop_llm_scorer(ctx.run_dir):
                print(f"    removed stale LLM-scorer artefacts: {', '.join(removed)}")
        report["total_minutes"] = round((time.time() - t0) / 60, 2)
        write_report(report_path, report)
        print(json.dumps(result, indent=2)[:3000], flush=True)
        return skip

    failed = run_ladder(stages, slots, lambda name, g: run_stage(name, args.config, args.set, g),
                        on_start, on_end, on_skip, done=done, skipped=skipped)
    write_report(report_path, report)
    write_report_md(ctx.run_dir)
    if failed:
        events.emit("run_end", status="failed", total_minutes=report.get("total_minutes", 0), failed_stage=failed)
        raise SystemExit(f"stage '{failed}' failed - see {report_path} (continue it later with --resume)")
    events.emit("run_end", status="ok", total_minutes=report.get("total_minutes", 0))
    print(f"\n=== done in {report.get('total_minutes', 0)} min -> {report_path}")


if __name__ == "__main__":
    main()
