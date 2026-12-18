"""Shared fixtures for the scoring tests."""
from __future__ import annotations

import os
import urllib.request
import uuid
from types import SimpleNamespace

import pytest


# ------------------------------------------------------------------ AWS: always Floci (CLAUDE.md), never a fake
FLOCI_HELP = ("AWS tests run against Floci: .\\argus.ps1 test starts it; or docker run -d -p 4566:4566 "
              "floci/floci:2.7.0 and set ARGUS_FLOCI_URL=http://localhost:4566")
FLOCI_ENV = {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_REGION": "ap-south-1",
             "AWS_DEFAULT_REGION": "ap-south-1"}


def floci_url() -> str:
    """ARGUS_FLOCI_URL, checked: the test fails (never skips) when Floci is not there."""
    url = os.environ.get("ARGUS_FLOCI_URL", "").rstrip("/")
    if not url:
        pytest.fail(FLOCI_HELP)
    try:
        urllib.request.urlopen(f"{url}/_localstack/health", timeout=5)
    except OSError as e:
        pytest.fail(f"Floci at {url} does not answer ({e}). {FLOCI_HELP}")
    return url


def floci_client(service: str):
    """A boto3 client on Floci, for fixtures that outlive one test (module scope)."""
    import boto3
    return boto3.client(service, endpoint_url=floci_url(), region_name="ap-south-1", aws_access_key_id="test",
                        aws_secret_access_key="test")


def unique(prefix: str = "argus-test") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def floci(monkeypatch):
    """Every boto3 client the code under test creates goes to Floci (AWS_ENDPOINT_URL, test credentials)."""
    url = floci_url()
    monkeypatch.setenv("AWS_ENDPOINT_URL", url)
    for k, v in FLOCI_ENV.items():
        monkeypatch.setenv(k, v)
    return SimpleNamespace(url=url, name=unique, client=floci_client)
