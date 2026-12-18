"""/api/v1/stream: relays to the stream service; the control key is added server-side; inputs validated first."""
from __future__ import annotations

import httpx

from app.infra.http_clients import StreamClient


def test_stream_down_gives_502_with_message(client):
    for path in ("/api/v1/stream/state", "/api/v1/stream/summary?minutes=30", "/api/v1/stream/events"):
        r = client.get(path)
        assert r.status_code == 502 and r.json()["error"] == "UPSTREAM_UNAVAILABLE"
    assert client.post("/api/v1/stream/producer", json={"action": "start"}).status_code == 502


def test_stream_inputs_are_validated_before_any_call(client):
    assert client.post("/api/v1/stream/producer", json={"action": "explode"}).status_code == 400
    assert client.post("/api/v1/stream/producer", json={"action": "start", "rate": 500}).status_code == 400
    assert client.post("/api/v1/stream/inject", json={"n": 0}).status_code == 400
    assert client.get("/api/v1/stream/summary?minutes=0").status_code == 400
    assert client.post("/api/v1/stream/shadow", json={"run": "../../etc"}).status_code == 400
    assert client.post("/api/v1/stream/shadow", json={"run": "argus_prod_a100"}).status_code == 502  # valid, stream down


def test_ports_and_origins_come_from_the_environment(monkeypatch):
    """docker-compose.yml passes ARGUS_CORS_ORIGINS as JSON and ARGUS_MLFLOW_PUBLIC_URL with the host ports."""
    from app.core.config import Settings
    monkeypatch.setenv("ARGUS_CORS_ORIGINS", '["http://localhost:3001", "http://127.0.0.1:3001"]')
    monkeypatch.setenv("ARGUS_MLFLOW_PUBLIC_URL", "http://localhost:5001")
    s = Settings()
    assert s.cors_origins == ["http://localhost:3001", "http://127.0.0.1:3001"]
    assert s.mlflow_public_url == "http://localhost:5001"


def test_branch_and_status_follow_the_one_rule(client, tree):
    """branch: what the run did (LLM when its scorer trained); run_status: argus_ft/run_status.py (same as the API)."""
    import json
    go = {"status": "ok", "verdict": "GO"}
    runs = {
        # name: (config, stages, gate/decision.json, serves the LLM scorer)
        "candidate": ({}, {"gate": {"status": "ok", "decision": "HYBRID", "branch": "HYBRID"}, "acceptance": go},
                      {"decision": "HYBRID"}, False),
        "rejected": ({}, {"gate": {"status": "ok", "decision": "LLM", "branch": "LLM"}, "sft_scorer": {"status": "ok"},
                          "acceptance": {**go, "verdict": "NO-GO", "failing": ["OBJ-03"]}}, {"decision": "LLM"}, True),
        "smoke": ({"test_run": True}, {"gate": {"status": "ok", "decision": "HYBRID", "branch": "LLM", "test_run": True},
                                       "sft_scorer": {"status": "ok"}, "acceptance": go},
                  {"decision": "HYBRID", "test_run": True}, True),
        "half": ({}, {"gate": {"status": "ok", "decision": "HYBRID", "branch": "HYBRID"}}, {"decision": "HYBRID"}, False),
        "mismatch": ({}, {"gate": {"status": "ok", "decision": "HYBRID", "branch": "HYBRID"}, "acceptance": go},
                     {"decision": "HYBRID"}, True),
    }
    for name, (config, stages, decision, llm) in runs.items():
        d = tree["outputs"] / name
        (d / "gate").mkdir(parents=True)
        (d / "gate" / "decision.json").write_text(json.dumps(decision))
        (d / "report.json").write_text(json.dumps({"config": config, "stages": stages}))
        if llm:
            (d / "scorer_student" / "fp8").mkdir(parents=True)
    got = {r["name"]: r for r in client.get("/api/v1/runs").json() if r["name"] in runs}
    assert {n: r["run_status"] for n, r in got.items()} == {
        "candidate": "candidate", "rejected": "rejected", "smoke": "test", "half": "unverified", "mismatch": "unverified"}
    assert got["candidate"]["run_status_reason"] is None and "acceptance" in got["half"]["run_status_reason"]
    assert got["smoke"]["gate"]["branch"] == "LLM" and got["smoke"]["gate"]["decision"] == "HYBRID"
    assert got["smoke"]["gate"]["test_run"] is True and got["candidate"]["gate"]["test_run"] is False


def test_the_platform_copy_of_the_status_rule_is_identical_to_trainings():
    """platform/app/infra/run_status.py is a copy of training/argus_ft/run_status.py (the platform image does not
    contain the training code): they must never drift."""
    from pathlib import Path
    here = Path(__file__).resolve().parents[1] / "app" / "infra" / "run_status.py"
    for training in (Path(__file__).resolve().parents[2] / "training" / "argus_ft" / "run_status.py",
                     Path("/training/argus_ft/run_status.py")):  # CI checkout | argus.ps1 test mount
        if training.exists():
            assert here.read_text(encoding="utf-8") == training.read_text(encoding="utf-8")
            return
    import pytest
    pytest.skip("training/argus_ft is not available to compare with")


def test_the_platform_ladder_is_the_training_ladder():
    """DEFAULT_LADDER lists the training stages (argus_ft/stages/__init__.py LADDER) in the same order."""
    import re
    from pathlib import Path

    from app.features.runs.service import DEFAULT_LADDER
    for training in (Path(__file__).resolve().parents[2] / "training" / "argus_ft" / "stages" / "__init__.py",
                     Path("/training/argus_ft/stages/__init__.py")):
        if training.exists():
            text = training.read_text(encoding="utf-8").split("LADDER = {", 1)[1].split("}", 1)[0]
            assert DEFAULT_LADDER == re.findall(r'^\s*"(\w+)":', text, re.M)
            return
    import pytest
    pytest.skip("training/argus_ft is not available to compare with")


def test_services_report_the_stream(client):
    assert client.get("/api/v1/services").json()["stream"] == "down"


async def test_every_stream_call_carries_the_key(container):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    stream = StreamClient(container.settings)
    stream.http = httpx.AsyncClient(base_url="http://stream:8003", transport=httpx.MockTransport(handler))
    assert await stream.control_call("producer", {"action": "start"}) == (200, {"ok": True})
    await stream.get("summary", minutes=5)
    assert seen[0].url.path == "/live/api/producer" and seen[0].headers["x-control-key"] == "local-control-key"
    assert seen[1].url.params["minutes"] == "5" and seen[1].headers["x-control-key"] == "local-control-key"
