"""Profiles (extends / overrides) and the job service (validation, commands, scheduler, cancel)."""
from __future__ import annotations

import pytest

from app.core.errors import BadRequest, Conflict, NotFound
from app.features.jobs.service import JobRequest, JobService
from app.infra.job_runner import ContainerState
from app.infra.profiles_repo import ProfileRepository


def test_profile_extends_and_overrides(tree):
    repo = ProfileRepository(tree["configs"])
    cfg = repo.resolve("smoke", ["pilot.lr=0.001", "gate.min_uplift=0.05", "new.section.key=7"])
    assert cfg["run_name"] == "smoke" and cfg["pilot"]["max_steps"] == 3          # child wins
    assert cfg["pilot"]["lr"] == 0.001 and cfg["pilot"]["max_steps"] == 3          # deep merge + override
    assert cfg["gate"]["min_uplift"] == 0.05 and cfg["new"]["section"]["key"] == 7  # typed YAML values, new paths


@pytest.mark.parametrize("override", ["no_equals", "=5", "max_length.sub=1"])
def test_bad_overrides_are_rejected(tree, override):
    with pytest.raises(BadRequest):
        ProfileRepository(tree["configs"]).resolve("smoke", [override])


def test_unknown_and_self_extending_profiles(tree):
    repo = ProfileRepository(tree["configs"])
    with pytest.raises(NotFound):
        repo.resolve("missing")
    with pytest.raises(BadRequest):
        repo.resolve("loop")


def test_profile_summary_reads_first_comment(tree):
    s = ProfileRepository(tree["configs"]).summary("smoke")
    assert s["description"] == "Smoke profile: tiny sizes" and s["extends"] == "base.yaml" and len(s["stages"]) == 4


def test_command_contains_every_choice(container):
    req = JobRequest(profile="smoke", run_name="r1", overrides=["pilot.lr=0.001"], stages=["pilot", "gate"],
                     skip_data_sync=True)
    cmd = JobService(container).build_command(req, "r1")
    assert cmd[:5] == ["python", "-m", "argus_ft.pipeline", "--config", "configs/smoke.yaml"]
    for part in ("run_name=r1", "pilot.lr=0.001", "pilot,gate", "--no-sync"):
        assert part in cmd


@pytest.mark.parametrize("req,error", [
    (dict(profile="smoke", run_name="Bad Name!"), BadRequest),
    (dict(profile="smoke", run_name="ok_run", stages=["not_a_stage"]), BadRequest),
    (dict(profile="smoke", run_name="ok_run", overrides=["gate.mode=llm"]), BadRequest),     # removed setting
    (dict(profile="smoke", run_name="ok_run", overrides=["reuse_from=sample_run"]), BadRequest),
    (dict(profile="smoke", run_name="sample_run"), Conflict),            # exists, no stages, no allow_existing
    (dict(profile="nope", run_name="ok_run"), NotFound),
])
def test_validation_errors(container, req, error):
    with pytest.raises(error):
        JobService(container).validate(JobRequest(**req))


def test_existing_run_allowed_for_stage_reruns_or_explicitly(container):
    svc = JobService(container)
    assert svc.validate(JobRequest(profile="smoke", run_name="sample_run", stages=["gate"]))[0] == "sample_run"
    assert svc.validate(JobRequest(profile="smoke", run_name="sample_run", allow_existing=True))[0] == "sample_run"


def test_a_run_that_stopped_half_way_resumes_from_its_report(container):
    svc = JobService(container)
    req = JobRequest(profile="smoke", run_name="sample_run", resume=True)
    assert svc.validate(req)[0] == "sample_run"                        # exists: resume implies continuing in it
    assert svc.build_command(req, "sample_run")[-1] == "--resume"
    with pytest.raises(BadRequest, match="nothing to resume"):
        svc.validate(JobRequest(profile="smoke", run_name="never_ran", resume=True))
    assert "--resume" not in svc.build_command(JobRequest(profile="smoke"), "r2")


def test_duplicate_active_job_is_a_conflict(container):
    svc = JobService(container)
    svc.create(JobRequest(profile="smoke", run_name="fresh"))
    with pytest.raises(Conflict):
        svc.create(JobRequest(profile="smoke", run_name="fresh"))


def test_scheduler_waits_for_gpu_then_runs_fifo(container, runner):
    svc = JobService(container)
    a = svc.create(JobRequest(profile="smoke", run_name="first"))
    b = svc.create(JobRequest(profile="smoke", run_name="second"))
    runner.holders = ["scoring"]
    svc.tick()
    assert runner.launched == [] and "stop serving" in container.jobs.get(a["id"])["message"]
    runner.holders = []
    svc.tick()
    assert [r for _, r, _ in runner.launched] == ["first"]          # oldest first, one at a time
    assert container.jobs.get(a["id"])["status"] == "running" and container.jobs.get(b["id"])["status"] == "queued"
    runner.states[f"cid-{a['id']}"] = ContainerState(running=False, exit_code=0)
    svc.tick()
    assert container.jobs.get(a["id"])["status"] == "succeeded"
    assert [r for _, r, _ in runner.launched] == ["first", "second"]


def test_scheduler_marks_failures_and_vanished_containers(container, runner):
    svc = JobService(container)
    a = svc.create(JobRequest(profile="smoke", run_name="crashy"))
    svc.tick()
    runner.states[f"cid-{a['id']}"] = ContainerState(running=False, exit_code=2)
    svc.tick()
    assert container.jobs.get(a["id"])["status"] == "failed" and container.jobs.get(a["id"])["exit_code"] == 2
    b = svc.create(JobRequest(profile="smoke", run_name="ghost_run"))
    svc.tick()
    runner.states.pop(f"cid-{b['id']}")
    svc.tick()
    assert container.jobs.get(b["id"])["message"] == "container disappeared"


def test_cancel_running_and_finished_jobs(container, runner):
    svc = JobService(container)
    a = svc.create(JobRequest(profile="smoke", run_name="stop_me"))
    svc.tick()
    assert svc.cancel(a["id"])["status"] == "cancelled" and runner.stopped == [f"cid-{a['id']}"]
    with pytest.raises(Conflict):
        svc.cancel(a["id"])


def test_a_job_cancelled_while_its_container_starts_is_stopped_not_resurrected(container, runner):
    svc = JobService(container)
    job = svc.create(JobRequest(profile="smoke", run_name="race_me"))
    launch = runner.launch

    def slow_launch(job_id, run_name, command):  # the user cancels while docker is still starting the container
        cid = launch(job_id, run_name, command)
        svc.cancel(job_id)
        return cid

    runner.launch = slow_launch
    svc.tick()
    assert container.jobs.get(job["id"])["status"] == "cancelled"
    assert runner.stopped == [f"cid-{job['id']}"] and not runner.states[f"cid-{job['id']}"].running


def test_a_finished_container_never_overwrites_a_cancel(container, runner):
    svc = JobService(container)
    job = svc.create(JobRequest(profile="smoke", run_name="done_or_not"))
    svc.tick()
    container.jobs.update(job["id"], status="cancelled")
    svc.tick()  # its container has exited meanwhile: the job stays cancelled
    assert container.jobs.get(job["id"])["status"] == "cancelled"


def test_profiles_resolve_their_gpu_sizes_as_the_trainer_does(tree):
    """argus_ft.config: a named configs/gpu/<N>gb.yaml sets per-device sizes, grad_accum = effective_batch /
    batch_size. The platform shows (and checks overrides against) the same numbers, and refuses what the trainer
    refuses on the VM: a grad_accum by hand, or a batch that does not divide the effective batch."""
    configs = tree["configs"]
    (configs / "gpu").mkdir()
    (configs / "gpu" / "48gb.yaml").write_text("pilot: {batch_size: 8}\n")
    (configs / "sized.yaml").write_text("extends: smoke.yaml\npilot: {batch_size: 16, effective_batch: 16}\ngpu: auto\n")
    repo = ProfileRepository(configs)
    assert "gpu" not in repo.names()                                                  # a folder, not a profile
    auto = repo.resolve("sized")
    assert (auto["pilot"]["batch_size"], auto["pilot"]["grad_accum"]) == (16, 1)    # auto: sized on the GPU
    small = repo.resolve("sized", ["gpu=48gb"])
    assert (small["pilot"]["batch_size"], small["pilot"]["grad_accum"]) == (8, 2)
    for bad in (["pilot.grad_accum=4"], ["gpu=48gb", "pilot.batch_size=3"], ["gpu=12gb"]):
        with pytest.raises(BadRequest):
            repo.resolve("sized", bad)
    assert repo.check_text("other", "extends: sized.yaml\ngpu: 48gb\n")["pilot"]["grad_accum"] == 2
    with pytest.raises(BadRequest):
        repo.check_text("other", "extends: sized.yaml\npilot: {grad_accum: 2}\n")
