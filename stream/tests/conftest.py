"""Every AWS call in these tests goes to Floci, a local AWS emulator in a container (CLAUDE.md: Floci only, no fakes).

    .\argus.ps1 test starts a throwaway Floci and sets ARGUS_FLOCI_URL; CI runs one as a service container. By hand:
    docker run -d -p 4566:4566 floci/floci:2.7.0   then   ARGUS_FLOCI_URL=http://localhost:4566 python -m pytest
Each test gets unique resource names (several suites share one Floci) and deletes what it created.
"""
from __future__ import annotations

import os
import time
import urllib.request
import uuid

import pytest


class Floci:
    def __init__(self, url: str):
        self.url = url

    @staticmethod
    def name(prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def client(service: str, **kw):
        from argus_stream.bus import aws_client
        return aws_client(service, **kw)


@pytest.fixture
def floci(monkeypatch) -> Floci:
    url = (os.getenv("ARGUS_FLOCI_URL") or "").rstrip("/")
    if not url:
        pytest.fail("AWS tests run against Floci: .\\argus.ps1 test starts it; or docker run -d -p 4566:4566 "
                    "floci/floci:2.7.0 and set ARGUS_FLOCI_URL=http://localhost:4566")
    try:
        assert urllib.request.urlopen(f"{url}/_localstack/health", timeout=10).status == 200
    except (OSError, AssertionError) as e:
        pytest.fail(f"Floci is not reachable at {url}: {e}")
    for k, v in {"AWS_ENDPOINT_URL": url, "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                 "AWS_REGION": "ap-south-1", "AWS_DEFAULT_REGION": "ap-south-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("KINESIS_ENDPOINT", raising=False)  # bus.kinesis_client then uses AWS_ENDPOINT_URL
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    return Floci(url)


@pytest.fixture
def streams(floci, monkeypatch):
    """Unique transactions / decisions stream names for this test, in every module that imported them; deleted after."""
    import argus_stream
    import argus_stream.processor as processor
    import argus_stream.producer as producer
    tx, dec = floci.name("argus-test-tx"), floci.name("argus-test-dec")
    for mod in (argus_stream, processor):
        monkeypatch.setattr(mod, "STREAM_TX", tx)
        monkeypatch.setattr(mod, "STREAM_DECISIONS", dec)
    monkeypatch.setattr(producer, "STREAM_TX", tx)
    yield tx, dec
    delete_streams(floci.client("kinesis"), [tx, dec])


def delete_streams(kin, names) -> None:
    for name in names:
        try:
            kin.delete_stream(StreamName=name, EnforceConsumerDeletion=True)
        except kin.exceptions.ResourceNotFoundException:
            continue
        wait_gone(kin, name)


def wait_gone(kin, name: str, seconds: float = 30) -> None:
    """Kinesis deletes a stream asynchronously (DELETING, then gone)."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            kin.describe_stream_summary(StreamName=name)
        except kin.exceptions.ResourceNotFoundException:
            return
        time.sleep(0.2)
    raise AssertionError(f"stream {name} still exists after {seconds} s")


def drain(reader, n: int, seconds: float = 20) -> list[dict]:
    """GetRecords until n records arrived (real Kinesis may return an empty first page)."""
    got: list[dict] = []
    deadline = time.time() + seconds
    while len(got) < n and time.time() < deadline:
        batch, _ = reader.read()
        got += batch
        reader.next_call.clear()  # no 200 ms pacing between test reads
        if len(got) < n:
            time.sleep(0.1)
    return got
