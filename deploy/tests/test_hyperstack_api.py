"""The Hyperstack key-pair check (deploy/hyperstack/hyperstack_api.py, used by hs.py and the retrain Lambda), with a
fake API transport: no request leaves the machine. A key pair of the same name that holds another public key must stop
the run before a VM exists, because that VM could never be reached by SSH and would bill until deleted."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HYPERSTACK = Path(__file__).resolve().parents[1] / "hyperstack"
sys.path.insert(0, str(HYPERSTACK))
import hyperstack_api as H  # noqa: E402

MINE = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519" + bytes(range(32))).decode() + " me@laptop"
OTHER = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519" + bytes(range(1, 33))).decode() + " old"


def raw(key: str) -> bytes:
    return base64.b64decode(key.split()[1])


class FakeAPI(H.Hyperstack):
    """Answers GET /core/keypairs with the given key pairs and records every call."""

    def __init__(self, keypairs: list[dict]):
        super().__init__("test-key")
        self.keypairs, self.calls = keypairs, []

    def call(self, method, path, body=None, ok404=False):
        self.calls.append((method, path, body))
        return {"keypairs": self.keypairs} if (method, path) == ("GET", "/core/keypairs") else {}


def stored(**fields) -> dict:
    return {"name": "argus-operator", "environment": {"name": "argus"}, **fields}


def posts(api: FakeAPI) -> list:
    return [c for c in api.calls if c[0] == "POST"]


def test_a_missing_key_pair_is_registered_with_this_public_key():
    api = FakeAPI([stored(name="someone-else")])
    api.ensure_keypair("argus-operator", "argus", MINE)
    assert posts(api) == [("POST", "/core/keypairs",
                           {"name": "argus-operator", "environment_name": "argus", "public_key": MINE})]


def test_the_same_key_is_reused_whatever_its_comment():
    api = FakeAPI([stored(public_key=MINE.rsplit(" ", 1)[0] + " a-different-comment")])
    api.ensure_keypair("argus-operator", "argus", MINE)
    assert posts(api) == []


def test_another_key_under_the_same_name_stops_before_any_vm():
    api = FakeAPI([stored(public_key=OTHER)])
    with pytest.raises(H.HyperstackError, match="different public key.*No VM was created"):
        api.ensure_keypair("argus-operator", "argus", MINE)
    assert posts(api) == []


@pytest.mark.parametrize("form", ["md5-colons", "md5-plain", "md5-prefixed", "sha256"])
def test_a_fingerprint_only_answer_is_compared_in_every_form(form):
    md5 = hashlib.md5(raw(MINE)).hexdigest()
    sha = "SHA256:" + base64.b64encode(hashlib.sha256(raw(MINE)).digest()).decode().rstrip("=")
    fingerprint = {"md5-colons": ":".join(md5[i:i + 2] for i in range(0, 32, 2)), "md5-plain": md5,
                   "md5-prefixed": "MD5:" + md5.upper(), "sha256": sha}[form]
    FakeAPI([stored(fingerprint=fingerprint)]).ensure_keypair("argus-operator", "argus", MINE)   # no error
    with pytest.raises(H.HyperstackError):
        FakeAPI([stored(fingerprint=fingerprint)]).ensure_keypair("argus-operator", "argus", OTHER)


def test_an_answer_without_key_or_fingerprint_reuses_the_key_pair_with_a_warning(capsys):
    api = FakeAPI([stored()])
    api.ensure_keypair("argus-operator", "argus", MINE)
    assert posts(api) == [] and "reused unchecked" in capsys.readouterr().err


def test_a_key_pair_of_the_same_name_in_another_environment_is_not_this_one():
    api = FakeAPI([stored(public_key=OTHER, environment={"name": "elsewhere"})])
    api.ensure_keypair("argus-operator", "argus", MINE)
    assert len(posts(api)) == 1


def test_hs_create_checks_the_key_pair_before_it_creates_a_vm(tmp_path, monkeypatch):
    """The order that makes the check worth having: a refused key pair means create_vm is never called."""
    spec = importlib.util.spec_from_file_location("hs_keypair_under_test", HYPERSTACK / "hs.py")
    hs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hs)
    key = tmp_path / "id_ed25519"
    key.write_text("private")
    (tmp_path / "id_ed25519.pub").write_text(MINE + "\n")
    monkeypatch.setenv("HYPERSTACK_SSH_KEY", str(key))
    monkeypatch.setattr(hs, "STATE", tmp_path / "hyperstack_vm.json")
    api = FakeAPI([stored(public_key=OTHER)])
    created = []
    monkeypatch.setattr(api, "create_vm", lambda *a, **k: created.append(a) or {"id": 1})
    monkeypatch.setattr(hs, "api", lambda: api)
    with pytest.raises(H.HyperstackError):
        hs.create("smoke")
    assert created == [] and not (tmp_path / "hyperstack_vm.json").exists()
    assert json.dumps(api.calls).count("/core/keypairs") == 1
