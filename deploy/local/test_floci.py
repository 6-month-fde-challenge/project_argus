"""The throwaway AWS emulator the test suites run against (Floci; CLAUDE.md: every AWS service is tested with Floci).

USAGE
    python deploy/local/test_floci.py up [--publish]   # start it (network argus-test, host argus-test-floci:4566)
    python deploy/local/test_floci.py down [--test-images]  # remove it and every container it started (Lambda,
                                                            # EC2, ...); --test-images: also the suites' images
    python deploy/local/test_floci.py clean            # remove EVERYTHING local AWS testing left: the rehearsal, this
                                                       # emulator, their volumes, every emulator and test image, the
                                                       # Terraform provider cache, dangling layers, unused build cache
    `.\\argus.ps1 test` runs up, the suites, then down --test-images (always); `.\\argus.ps1 clean` runs clean.
    CI runs up / down. On Linux: python3.

The suites read ARGUS_FLOCI_URL=http://argus-test-floci:4566. Test containers join the network argus-test; a test
process on the host (CI) maps the name to 127.0.0.1 and uses --publish (port 4566 on 127.0.0.1). Lambda functions the
tests invoke run in containers on the same network and are thrown away after each call.

`down` removes exactly what `up` and the tests started: the emulator, the containers it created after it started
(identified by Floci's label `floci=true` and their creation time; the AWS rehearsal's own, deploy/local/rehearse.py,
are never touched) and the network. The emulator images stay cached for the next run (about 2 GB: downloading them
again every time would be slow); `clean` removes them too, and the next run downloads them again.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True                             # no __pycache__ left in the checkout
sys.path.insert(0, str(Path(__file__).resolve().parent))   # dockerclean, rehearse: next to this file
from dockerclean import created, remove_containers, remove_floci_networks  # noqa: E402,F401

IMAGE = "floci/floci:2.7.0"
NAME, NETWORK = "argus-test-floci", "argus-test"
URL = f"http://{NAME}:4566"
ENV = {"FLOCI_DEFAULT_REGION": "ap-south-1", "FLOCI_HOSTNAME": NAME, "FLOCI_SERVICES_UI_ENABLED": "false",
       "FLOCI_SERVICES_LAMBDA_DOCKER_NETWORK": NETWORK, "FLOCI_SERVICES_LAMBDA_EPHEMERAL": "true",
       "FLOCI_SERVICES_LAMBDA_CONTAINER_NAME_PREFIX": "argus-test-lambda-",
       "FLOCI_SERVICES_ECR_REGISTRY_CONTAINER_NAME": "argus-test-ecr"}
REHEARSAL = ("argus-aws-local",)          # names of the rehearsal's emulator containers (rehearse.py EMULATOR)
REHEARSAL_STACK = "argus-local"           # resource ids of the rehearsal's stack (rehearse.py STACK_PREFIX)
# What local AWS testing downloads: the emulator, and what Floci 2.7.0 pulls to run AWS services as containers
# (Lambda runtime of deploy/terraform/modules/functions, EC2 instances, RDS, ECR, and the base of the network helper it
# builds itself, label io.floci.helper.recipe-sha256). Changing the Floci version: check this list (`clean` reports
# any image still mentioning floci).
EMULATOR_IMAGES = (IMAGE, "public.ecr.aws/lambda/python:3.13", "public.ecr.aws/amazonlinux/amazonlinux:2023",
                   "postgres:17-alpine", "registry:2", "alpine:3.21")
HELPER_LABEL = "io.floci.helper.recipe-sha256"
# the web console the Live stream's Floci starts (compose service `floci`, `.\argus.ps1 stream`; docker-compose.yml)
STREAM_CONSOLE = "argus-stream-floci-ui"
TEST_IMAGES = ("argus-platform:test", "argus-stream:test")   # rebuilt by every `argus.ps1 test` (build cache: seconds)


# what Floci puts in front of the container names it is given (the ECR registry runs as floci-aws-<name>)
FLOCI_PREFIX = "floci-aws-"


def docker(*args: str, check: bool = True) -> str:
    r = subprocess.run(["docker", *args], text=True, capture_output=True, encoding="utf-8")
    if check and r.returncode != 0:
        sys.exit(f"docker {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()}")
    return (r.stdout or "").strip()


def started_by_us(rows: list[dict], since: str) -> list[str]:
    """Containers Floci created after our emulator started, except the rehearsal's. rows: docker inspect output."""
    out = []
    for c in rows:
        labels, name = c["Config"].get("Labels") or {}, c["Name"].lstrip("/")
        if labels.get("floci") != "true" or created(c["Created"]) < created(since):
            continue
        if name.removeprefix(FLOCI_PREFIX).startswith(REHEARSAL) or labels.get("io.floci.resource-id", "").startswith(REHEARSAL_STACK):
            continue
        out.append(name)
    return out


def on_network() -> list[str]:
    """Every container on the test network: the suites' containers (`docker run --rm --network argus-test`, still
    running when a run is interrupted) and the Lambda containers. Only test runs use this network."""
    return docker("ps", "-a", "--filter", f"network={NETWORK}", "--format", "{{.Names}}", check=False).split()


def leftovers() -> list[str]:
    since = docker("inspect", "--format", "{{.Created}}", NAME, check=False)
    ids = docker("ps", "-aq", "--filter", "label=floci=true", check=False).split()
    named = [n for n in docker("ps", "-a", "--format", "{{.Names}}", check=False).split()
             if n.removeprefix(FLOCI_PREFIX).startswith(("argus-test-lambda-", "argus-test-ecr"))]
    ours = set(named) | set(on_network())
    if since and ids:
        ours |= set(started_by_us(json.loads(docker("inspect", *ids)), since))
    return sorted(ours - {NAME})


def remove_images(images) -> list[str]:
    """Remove the images that exist and no container uses; -> those still present (in use)."""
    present = [i for i in images if docker("images", "-q", i, check=False)]
    if present:
        docker("rmi", *present, check=False)
    return [i for i in present if docker("images", "-q", i, check=False)]


def down(test_images: bool = False) -> None:
    gone = leftovers()
    since = docker("inspect", "--format", "{{.Created}}", NAME, check=False) or None
    run = lambda *a: docker(*a, check=False)  # noqa: E731
    problems = remove_containers([NAME, *gone], run)                                 # with their volumes
    if since:                                                                         # the EC2 tests' VPC networks
        problems += remove_floci_networks(since, run)
    if docker("network", "ls", "-q", "--filter", f"name=^{NETWORK}$", check=False):
        docker("network", "rm", NETWORK, check=False)
    if docker("network", "ls", "-q", "--filter", f"name=^{NETWORK}$", check=False):
        problems.append(f"network {NETWORK}")
    if test_images:
        problems += remove_images(TEST_IMAGES)
        docker("image", "prune", "-f", check=False)
    if problems:
        sys.exit(f"could not remove: {problems}")
    print(f"test Floci removed ({len(gone)} container(s) it or the suites started, with their volumes)"
          + (", test images removed" if test_images else ""))


def rehearsal_down() -> None:
    """The AWS rehearsal's own `down`: it knows exactly what it started (deploy/local/rehearse.py)."""
    import rehearse
    rehearse.down()


def clean() -> None:
    """Everything local AWS testing created, images included. Containers the user runs from those images (the compose
    `floci` service of `.\\argus.ps1 stream`) are left alone, with their image, and reported."""
    rehearsal_down()
    down(test_images=True)
    import rehearse
    if not docker("ps", "-q", "--filter", "label=com.docker.compose.service=floci", check=False):  # left by a killed Floci
        remove_containers([STREAM_CONSOLE, FLOCI_PREFIX + STREAM_CONSOLE], lambda *a: docker(*a, check=False))
    if docker("volume", "inspect", "--format", "{{.Name}}", rehearse.PLUGINS, check=False) == rehearse.PLUGINS:
        docker("volume", "rm", rehearse.PLUGINS, check=False)       # the Terraform provider cache
    for v in docker("volume", "ls", "-q", "--filter", "label=floci=true", "--filter", "dangling=true", check=False).split():
        docker("volume", "rm", v, check=False)                      # Floci volumes no container uses any more
    remove_floci_networks(None, lambda *a: docker(*a, check=False))  # Floci VPC networks no container uses any more
    docker("builder", "prune", "-f", check=False)                   # build cache no image uses (rebuilds download again)
    helpers = docker("images", "-q", "--filter", f"label={HELPER_LABEL}", check=False).split()
    kept = remove_images([*EMULATOR_IMAGES, *helpers, rehearse.TF_IMAGE, rehearse.AWS_CLI_IMAGE,  # + the rehearsal's
                         rehearse.FLOCI_UI_IMAGE,                                 # and the web console
                         rehearse.MLFLOW_IMAGE, rehearse.HANDOVER_CLI_IMAGE])     # (an interrupted hand-over flow)
    docker("image", "prune", "-f", check=False)
    rest = [i for i in docker("images", "--format", "{{.Repository}}:{{.Tag}}", check=False).split()
            if "floci" in i or i in (*EMULATOR_IMAGES, *TEST_IMAGES)]
    print("local AWS testing removed: no container, network, volume or image left"
          if not rest else f"still present (in use by a running container: stop it first): {sorted(set(rest + kept))}")


def up(publish: bool) -> None:
    down()
    docker("network", "create", NETWORK)
    ports = ["-p", "127.0.0.1:4566:4566"] if publish else []
    docker("run", "-d", "--name", NAME, "--network", NETWORK, *ports, "-v", "/var/run/docker.sock:/var/run/docker.sock",
           *[x for k, v in ENV.items() for x in ("-e", f"{k}={v}")], IMAGE)
    for _ in range(60):     # the image's own healthcheck (/_localstack/health)
        if docker("inspect", "--format", "{{.State.Health.Status}}", NAME, check=False) == "healthy":
            print(f"test Floci up: ARGUS_FLOCI_URL={URL} (network {NETWORK})")
            return
        time.sleep(1)
    sys.exit(f"{NAME} did not become healthy: docker logs {NAME}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["up", "down", "clean"])
    ap.add_argument("--publish", action="store_true", help="also on 127.0.0.1:4566 (tests running on the host: CI)")
    ap.add_argument("--test-images", action="store_true", help="down: also remove the suites' images")
    a = ap.parse_args(argv)
    if a.command == "up":
        up(a.publish)
    elif a.command == "down":
        down(a.test_images)
    else:
        clean()


if __name__ == "__main__":
    main()
