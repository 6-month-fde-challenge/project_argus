"""The AWS console refuses the local-only features on the server, not only in its navigation (core/deployment.py).

Profiles (YAML in the checkout), settings (.env), operations (host commands) and the AWS deployment page belong to the
local UI. A request to any of their routes on AWS must be refused before it reaches the feature.
"""
from __future__ import annotations

import pytest

from app.core.deployment import AWS_REFUSAL

LOCAL_ONLY = [
    ("get", "/api/v1/profiles", None),
    ("get", "/api/v1/profiles/smoke", None),
    ("post", "/api/v1/profiles/smoke/validate", {"yaml": "run_name: x\n"}),
    ("put", "/api/v1/profiles/smoke", {"yaml": "run_name: x\n"}),
    ("post", "/api/v1/profiles", {"name": "mine", "extends": "smoke", "overrides": []}),
    ("delete", "/api/v1/profiles/smoke", None),
    ("get", "/api/v1/settings", None),
    ("put", "/api/v1/settings", {"changes": {"EVENTS_PER_SEC": "3"}}),
    ("post", "/api/v1/settings/apply", {}),
    ("get", "/api/v1/settings/changes", None),
    ("get", "/api/v1/ops/agent", None),
    ("get", "/api/v1/ops/catalog", None),
    ("post", "/api/v1/ops/preview", {"action": "hs_status", "params": {}}),
    ("post", "/api/v1/ops/actions", {"action": "hs_status", "params": {}}),
    ("get", "/api/v1/ops/actions", None),
    ("get", "/api/v1/aws", None),
    ("post", "/api/v1/aws/sync", {}),
    ("post", "/api/v1/aws/deploy", {}),
    ("post", "/api/v1/aws/destroy", {}),
]


@pytest.mark.parametrize("method,path,body", LOCAL_ONLY)
def test_every_local_only_route_is_refused_on_aws(client, container, method, path, body):
    container.settings.deployment = "aws"
    r = client.request(method.upper(), path, json=body)
    assert r.status_code == 409, (path, r.status_code, r.text)
    assert r.json() == {"error": "CONFLICT", "message": AWS_REFUSAL}


def test_a_profile_cannot_be_changed_through_the_aws_console(client, container, tree):
    """The gap this guard closes: the nav hid Profiles, but PUT /profiles still wrote the YAML."""
    container.settings.deployment = "aws"
    before = (tree["configs"] / "smoke.yaml").read_text()
    r = client.put("/api/v1/profiles/smoke", json={"yaml": "extends: base.yaml\nrun_name: changed\n"})
    assert r.status_code == 409
    assert (tree["configs"] / "smoke.yaml").read_text() == before


def test_the_local_ui_still_has_them(client, container):
    container.settings.deployment = "local"
    assert client.get("/api/v1/profiles").status_code == 200
    assert client.get("/api/v1/profiles/smoke").status_code == 200


def test_shared_routes_stay_open_on_aws(client, container):
    container.settings.deployment = "aws"
    assert client.get("/api/v1/runs").status_code == 200
    assert client.get("/api/v1/runs/sample_run").status_code == 200
