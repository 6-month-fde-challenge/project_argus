"""Shared fixtures: every AWS call in these tests goes to Floci (the AWS emulator, floci/floci), never to AWS.

ARGUS_FLOCI_URL points at it: `.\\argus.ps1 test` and CI start one; by hand:
    docker run -d -p 4566:4566 floci/floci:2.7.0   and   ARGUS_FLOCI_URL=http://localhost:4566
"""
from __future__ import annotations

import json
import os
import urllib.request
import uuid

import pytest

REGION = "ap-south-1"


class Floci:
    """The emulator for one test: unique names, boto3 clients on it, and cleanup of what the test created."""

    def __init__(self, url: str):
        self.url = url
        self._buckets: list[str] = []
        self._cleanup: list = []

    def name(self, prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:10]}".lower()

    def client(self, service: str):
        import boto3
        return boto3.client(service, region_name=REGION, endpoint_url=self.url)

    def bucket(self, prefix: str = "argus-test", versioned: bool = False) -> str:
        name = self.name(prefix)
        s3 = self.client("s3")
        s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": REGION})
        if versioned:
            s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
        self._buckets.append(name)
        return name

    def put(self, bucket: str, key: str, body: bytes) -> None:
        self.client("s3").put_object(Bucket=bucket, Key=key, Body=body)

    def keys(self, bucket: str, prefix: str = "") -> list[str]:
        out = []
        for page in self.client("s3").get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            out += [o["Key"] for o in page.get("Contents", [])]
        return sorted(out)

    def body(self, bucket: str, key: str) -> bytes:
        return self.client("s3").get_object(Bucket=bucket, Key=key)["Body"].read()

    def topic(self) -> tuple[str, str]:
        """An SNS topic with an SQS queue subscribed: (topic arn, queue url) - read it with messages()."""
        sns, sqs = self.client("sns"), self.client("sqs")
        name = self.name("argus-test")
        arn = sns.create_topic(Name=name)["TopicArn"]
        url = sqs.create_queue(QueueName=name)["QueueUrl"]
        qarn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        sns.subscribe(TopicArn=arn, Protocol="sqs", Endpoint=qarn)
        self._cleanup += [lambda: sns.delete_topic(TopicArn=arn), lambda: sqs.delete_queue(QueueUrl=url)]
        return arn, url

    def messages(self, queue_url: str, wait: int = 2) -> list[dict]:
        """SNS notifications on the queue: [{"Subject", "Message"}] (consumed)."""
        sqs, out = self.client("sqs"), []
        while True:
            got = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=wait).get("Messages", [])
            if not got:
                return out
            for m in got:
                out.append(json.loads(m["Body"]))
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
            wait = 0

    def on_cleanup(self, fn) -> None:
        self._cleanup.append(fn)

    def close(self) -> None:
        for fn in reversed(self._cleanup):
            try:
                fn()
            except Exception:  # noqa: BLE001 - best effort; the emulator is throwaway
                pass
        s3 = self.client("s3")
        for b in self._buckets:
            try:
                for page in s3.get_paginator("list_object_versions").paginate(Bucket=b):
                    objs = [{"Key": o["Key"], "VersionId": o["VersionId"]}
                            for o in page.get("Versions", []) + page.get("DeleteMarkers", [])]
                    if objs:
                        s3.delete_objects(Bucket=b, Delete={"Objects": objs, "Quiet": True})
                s3.delete_bucket(Bucket=b)
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture
def floci(monkeypatch):
    url = os.environ.get("ARGUS_FLOCI_URL", "").rstrip("/")
    if not url:
        pytest.fail("AWS tests run against Floci: .\\argus.ps1 test starts it; or docker run -d -p 4566:4566 "
                    "floci/floci:2.7.0 and set ARGUS_FLOCI_URL=http://localhost:4566")
    try:
        urllib.request.urlopen(f"{url}/_localstack/health", timeout=10)
    except OSError as e:
        pytest.fail(f"Floci is not reachable at {url} ({e})")
    for k, v in {"AWS_ENDPOINT_URL": url, "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                 "AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    f = Floci(url)
    yield f
    f.close()
