"""The ladder scheduler (argus_ft/schedule.py) and --resume, with fake stages: no GPU, no model, no dataset.

One GPU must keep the exact ladder order; several GPUs may run the scorer and explainer branches at once but never a
stage before the files it reads exist; a failure stops new starts; a resumed run skips what finished before.
"""
from __future__ import annotations

import threading
import time

import pytest

from argus_ft.config import load_config
from argus_ft.pipeline import effective_overrides, parse_args, write_report
from argus_ft.schedule import DEPENDS, depends_on, gpu_slots, resume_state, run_ladder

CONFIGS = __import__("pathlib").Path(__file__).resolve().parents[1] / "configs"
LADDER = list(load_config(CONFIGS / "base.yaml").stages)


class Recorder:
    """Fake stages: each records its start/end; `fail` names stages that fail; `skip` = the gate's HYBRID result."""

    def __init__(self, fail=(), skip=(), seconds=0.02):
        self.fail, self.skip, self.seconds = set(fail), list(skip), seconds
        self.log: list[tuple[str, str, int | None]] = []
        self.skipped: list[str] = []
        self.lock = threading.Lock()
        self.active = self.peak = 0

    def run_one(self, name, gpu):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.seconds)
        with self.lock:
            self.active -= 1
        result = {"status": "failed" if name in self.fail else "ok"}
        if name == "gate" and self.skip:
            result["skip_stages"] = self.skip
        return result

    def on_start(self, name, gpu):
        self.log.append(("start", name, gpu))

    def on_end(self, name, result):
        self.log.append(("end", name, None))
        return set(result.get("skip_stages") or [])

    def on_skip(self, name):
        self.skipped.append(name)

    def started(self):
        return [n for kind, n, _ in self.log if kind == "start"]

    def run(self, stages=LADDER, slots=1, **kw):
        return run_ladder(stages, slots, self.run_one, self.on_start, self.on_end, self.on_skip, **kw)


def test_the_shipped_ladder_has_every_dependency_in_it():
    for stage, needs in DEPENDS.items():
        assert stage in LADDER and all(n in LADDER for n in needs)
        assert all(LADDER.index(n) < LADDER.index(stage) for n in needs)  # never a dependency that runs later


def test_one_gpu_keeps_the_exact_ladder_order():
    r = Recorder()
    assert r.run(slots=1) is None
    assert r.started() == LADDER and r.peak == 1
    assert all(gpu is None for kind, _, gpu in r.log if kind == "start")  # one slot: the stage sees every GPU


def test_two_gpus_run_the_scorer_and_explainer_branches_at_once_and_respect_every_input():
    r = Recorder(seconds=0.05)
    assert r.run(slots=2) is None
    assert sorted(r.started()) == sorted(LADDER) and r.peak == 2
    order = [(kind, n) for kind, n, _ in r.log]
    for stage in LADDER:
        for need in depends_on(stage, LADDER):
            assert order.index(("end", need)) < order.index(("start", stage)), (need, stage)
    gpus = {n: gpu for kind, n, gpu in r.log if kind == "start"}
    assert {gpus["sft_scorer"], gpus["sft_explainer"]} == {0, 1}   # side by side, one GPU each


def test_a_failure_stops_new_stages_but_lets_running_ones_finish():
    r = Recorder(fail={"sft_scorer"}, seconds=0.05)
    assert r.run(slots=2) == "sft_scorer"
    started = r.started()
    assert "sft_explainer" in started                       # was running next to it: finished, kept for --resume
    assert "distill_scorer" not in started and "quantize" not in started
    assert ("end", "sft_explainer", None) in r.log


def test_one_gpu_stops_at_the_first_failure_as_before():
    r = Recorder(fail={"pilot"})
    assert r.run(slots=1) == "pilot"
    assert r.started() == LADDER[: LADDER.index("pilot") + 1]


def test_hybrid_skips_the_llm_scorer_stages_and_the_rest_still_run():
    r = Recorder(skip=["sft_scorer", "distill_scorer"])
    assert r.run(slots=1) is None
    assert "sft_scorer" not in r.started() and "distill_scorer" not in r.started()
    assert r.skipped == ["sft_scorer", "distill_scorer"]
    assert r.started()[-1] == "registry" and "quantize" in r.started()


def test_resume_skips_finished_stages_and_keeps_the_gates_branch():
    report = {"stages": {s: {"status": "ok"} for s in LADDER[: LADDER.index("dpo")]}}
    report["stages"]["gate"]["skip_stages"] = ["sft_scorer", "distill_scorer"]
    report["stages"]["dpo"] = {"status": "failed", "error": "OOM"}
    done, skipped = resume_state(report, LADDER)
    assert "dpo" not in done and "cpt" in done and skipped == {"sft_scorer", "distill_scorer"}
    r = Recorder()
    assert r.run(slots=1, done=done, skipped=skipped) is None
    assert r.started() == ["dpo", "distill_explainer", "quantize", "memorisation", "calibrate", "acceptance", "registry"]


def test_a_stage_whose_runner_breaks_is_a_failed_stage():
    def boom(name, gpu):
        raise RuntimeError("spawn failed")
    ended = []
    failed = run_ladder(["data_checks", "features"], 1, boom, lambda *a: None,
                        lambda n, res: ended.append((n, res["status"])) or set(), lambda n: None)
    assert failed == "data_checks" and ended == [("data_checks", "failed")]


@pytest.mark.parametrize("setting,visible,slots", [
    ("auto", 0, 1), ("auto", 1, 1), ("auto", 4, 4), (1, 4, 1), (2, 4, 2), (8, 2, 2), (None, 2, 2), ("3", 8, 3)])
def test_gpu_slots(setting, visible, slots):
    assert gpu_slots(setting, visible) == slots


@pytest.mark.parametrize("bad", [0, -1, "many"])
def test_gpu_slots_refuses_nonsense(bad):
    with pytest.raises(ValueError):
        gpu_slots(bad, 2)


def test_every_profile_resolves_gpus():
    for name in ("base", "prod_a100", "smoke"):
        assert gpu_slots(load_config(CONFIGS / f"{name}.yaml").get("gpus", "auto"), 1) == 1


def test_resume_reuses_the_recorded_overrides_first():
    report = {"overrides": ["run_name=argus_x", "pilot.max_steps=30"]}
    assert effective_overrides(report, ["dpo.max_pairs=10"], True) == [
        "run_name=argus_x", "pilot.max_steps=30", "dpo.max_pairs=10"]
    assert effective_overrides(report, ["pilot.max_steps=30"], True) == ["run_name=argus_x", "pilot.max_steps=30"]
    assert effective_overrides(report, ["a=1"], False) == ["a=1"]


def test_the_runner_accepts_resume():
    a = parse_args(["--config", "configs/smoke.yaml", "--resume", "--set", "a=1"])
    assert a.resume and a.set == ["a=1"]


def test_report_json_is_replaced_in_one_step(tmp_path):
    path = tmp_path / "report.json"
    write_report(path, {"stages": {"a": {"status": "ok"}}})
    assert __import__("json").loads(path.read_text())["stages"]["a"]["status"] == "ok"
    assert [p.name for p in tmp_path.iterdir()] == ["report.json"]   # no temporary file left behind
