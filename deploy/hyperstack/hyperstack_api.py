"""A small client for the Hyperstack (Infrahub) API v1, standard library only.

Used by deploy/hyperstack/hs.py on your machine, and packaged into the AWS retrain Lambda (deploy/terraform/modules/functions/src),
so both create, find and delete the training VM the same way. Docs: https://docs.hyperstack.cloud/docs/api-reference
Authentication: the `api_key` header (HYPERSTACK_API_KEY). Nothing here prints the key.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request

API = "https://infrahub-api.nexgencloud.com/v1"


class HyperstackError(RuntimeError):
    pass


def key_blob(public_key: str) -> str:
    """The `type base64` part of an OpenSSH public key line: the comment does not identify the key."""
    return " ".join(public_key.split()[:2])


def key_fingerprints(public_key: str) -> set[str]:
    """Every form a fingerprint of this public key may be written in: MD5 (colon-separated or plain hex, as the
    Hyperstack schema shows) and OpenSSH's SHA256:<base64>. Empty if the line is not an OpenSSH public key."""
    parts = public_key.split()
    try:
        raw = base64.b64decode(parts[1], validate=True)
    except (IndexError, binascii.Error, ValueError):
        return set()
    md5 = hashlib.md5(raw, usedforsecurity=False).hexdigest()
    sha = base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    return {md5, ":".join(md5[i:i + 2] for i in range(0, 32, 2)), f"sha256:{sha.lower()}"}


def same_key(stored: dict, public_key: str) -> bool | None:
    """Does a key pair returned by the API hold this public key? None when the response carries neither the key nor a
    fingerprint (then nothing can be compared)."""
    if (stored.get("public_key") or "").strip():
        return key_blob(stored["public_key"]) == key_blob(public_key)
    fingerprint = (stored.get("fingerprint") or "").strip().lower()
    if fingerprint:
        return fingerprint.removeprefix("md5:") in key_fingerprints(public_key)
    return None


class Hyperstack:
    def __init__(self, api_key: str, base: str = API, timeout: float = 60):
        if not api_key:
            raise HyperstackError("HYPERSTACK_API_KEY is not set (Hyperstack console -> API keys)")
        self.key, self.base, self.timeout = api_key, base.rstrip("/"), timeout

    # ------------------------------------------------------------------ transport
    def call(self, method: str, path: str, body: dict | None = None, ok404: bool = False) -> dict:
        req = urllib.request.Request(f"{self.base}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"api_key": self.key, "Accept": "application/json",
                                              "Content-Type": "application/json"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    text = r.read().decode() or "{}"
                    return json.loads(text)
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")
                if e.code == 404 and ok404:
                    return {}
                if e.code in (429, 502, 503, 504) and attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise HyperstackError(f"{method} {path}: HTTP {e.code} {text[:300]}") from None
            except (urllib.error.URLError, OSError) as e:
                if attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise HyperstackError(f"{method} {path}: {e}") from None
        raise HyperstackError(f"{method} {path}: no answer")

    # ------------------------------------------------------------------ setup objects (idempotent)
    def ensure_environment(self, name: str, region: str) -> None:
        envs = self.call("GET", "/core/environments").get("environments", [])
        for e in envs:
            if e.get("name") == name:
                if e.get("region") and e["region"] != region:
                    raise HyperstackError(f"environment {name} is in {e['region']}, not {region}")
                return
        self.call("POST", "/core/environments", {"name": name, "region": region})

    def ensure_keypair(self, name: str, environment: str, public_key: str) -> None:
        """Register `public_key` as key pair `name`, or reuse the existing one, but only if it holds the same key: a VM
        created with another key could never be reached by SSH, and would bill until deleted. Checked before any VM
        is created."""
        for k in self.call("GET", "/core/keypairs").get("keypairs", []):
            env = k.get("environment") or {}
            if k.get("name") == name and (env.get("name") if isinstance(env, dict) else env) == environment:
                same = same_key(k, public_key)
                if same is False:
                    raise HyperstackError(
                        f"key pair {name} in environment {environment} holds a different public key than this one "
                        "(the .pub of HYPERSTACK_SSH_KEY; in AWS: HYPERSTACK_SSH_PUBLIC_KEY of the training secret). "
                        f"Delete key pair {name} in the Hyperstack console (Key Pairs), or set HYPERSTACK_KEYPAIR to a "
                        "new name, then run again. No VM was created.")
                if same is None:
                    print(f"warning: the API does not show the public key of key pair {name}; it is reused unchecked "
                          "(if SSH to the new VM is refused, delete the key pair in the console)", file=sys.stderr)
                return
        self.call("POST", "/core/keypairs", {"name": name, "environment_name": environment,
                                             "public_key": public_key.strip()})

    def flavors(self, region: str) -> list[dict]:
        """The GPU machine sizes of a region (GET /core/flavors: data[] = {gpu, region_name, flavors[]}) ->
        [{name, gpu, gpu_count, cpu, ram, stock_available}], GPU flavors only, by GPU model and count."""
        body = self.call("GET", f"/core/flavors?region={region}")
        out = []
        for group in body.get("data") or []:
            for f in group.get("flavors") or []:
                if not f.get("gpu_count"):
                    continue
                if f.get("region_name") and f["region_name"] != region:
                    continue
                out.append({k: f.get(k) for k in ("name", "gpu", "gpu_count", "cpu", "ram", "stock_available")})
        return sorted(out, key=lambda f: (str(f["gpu"]), f["gpu_count"] or 0, str(f["name"])))

    def image_names(self, region: str) -> list[str]:
        """Every image name offered in a region (the response nests images per region)."""
        body = self.call("GET", f"/core/images?region={region}")
        names: list[str] = []

        def walk(x):
            if isinstance(x, dict):
                if isinstance(x.get("name"), str) and ("size" in x or "version" in x or "type" in x):
                    names.append(x["name"])
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        walk(body.get("images", body))
        return sorted(set(names))

    # ------------------------------------------------------------------ virtual machines
    def create_vm(self, name: str, environment: str, flavor: str, image: str, keypair: str,
                  user_data: str | None = None, labels: list[str] | None = None) -> dict:
        body = {"name": name, "environment_name": environment, "flavor_name": flavor, "image_name": image,
                "key_name": keypair, "assign_floating_ip": True, "count": 1, "labels": labels or ["argus"]}
        if user_data:
            body["user_data"] = user_data
        out = self.call("POST", "/core/virtual-machines", body)
        instances = out.get("instances") or []
        if not instances:
            raise HyperstackError(f"VM not created: {out.get('message', out)}")
        return instances[0]

    def vm(self, vm_id: int | str) -> dict:
        return self.call("GET", f"/core/virtual-machines/{vm_id}", ok404=True).get("instance") or {}

    def vms(self, prefix: str = "") -> list[dict]:
        return [v for v in self.call("GET", "/core/virtual-machines").get("instances", [])
                if v.get("name", "").startswith(prefix)]

    def wait_active(self, vm_id: int | str, minutes: float = 20) -> dict:
        """Until the VM is ACTIVE with a public (floating) IP."""
        deadline = time.time() + minutes * 60
        while time.time() < deadline:
            v = self.vm(vm_id)
            status = (v.get("status") or "").upper()
            if status in ("ERROR", "DELETED"):
                raise HyperstackError(f"VM {vm_id} is {status}")
            if status == "ACTIVE" and v.get("floating_ip"):
                return v
            time.sleep(15)
        raise HyperstackError(f"VM {vm_id} not ACTIVE with a public IP after {minutes:.0f} min")

    def allow_ssh(self, vm_id: int | str, cidr: str) -> None:
        """Inbound TCP 22 from one address only (the VM has no other inbound rule: it serves nothing)."""
        try:
            self.call("POST", f"/core/virtual-machines/{vm_id}/sg-rules", {
                "direction": "ingress", "protocol": "tcp", "ethertype": "IPv4", "remote_ip_prefix": cidr,
                "port_range_min": 22, "port_range_max": 22})
        except HyperstackError as e:
            if "already" not in str(e).lower() and "exist" not in str(e).lower():
                raise

    def delete_vm(self, vm_id: int | str) -> bool:
        """True when a VM was deleted, False when it was already gone."""
        if not self.vm(vm_id):
            return False
        self.call("DELETE", f"/core/virtual-machines/{vm_id}", ok404=True)
        return True


def vm_name(prefix: str, run: str) -> str:
    """The training VM's name carries its run (the retrain Lambda's reaper reads it back): <prefix>-<run with ->."""
    return f"{prefix}-{run.replace('_', '-')}"[:50]


def run_of(prefix: str, name: str) -> str:
    return name[len(prefix) + 1:].replace("-", "_") if name.startswith(prefix + "-") else ""
