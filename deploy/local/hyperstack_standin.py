"""A stand-in for the Hyperstack (Infrahub) API v1, for the local rehearsal only (deploy/local/rehearse.py training).

Hyperstack is not AWS, so the rehearsal may not call it (CLAUDE.md: no real Hyperstack from tests): the retrain Lambda
on the emulator is pointed here (its HYPERSTACK_API_URL, which only the rehearsal sets). It answers the calls
deploy/hyperstack/hyperstack_api.py makes (environments, key pairs, flavors, virtual machines) the way the API documents
them, keeps the VMs in /state/vms.json, and writes each new VM's cloud-init script (user_data) to
/state/vm-<id>.user_data: rehearse.py then "boots" the VM by running that script in its VM stand-in container.
A call without the api_key header is refused (401), as Hyperstack does. The key is never logged or stored.

    python hyperstack_standin.py [port]      (in a pinned Python image, on the rehearsal's Docker network)
"""
from __future__ import annotations

import json
import re
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE = Path("/state")
LOCK = threading.Lock()
FLAVORS = [{"name": n, "gpu": "A100-80G-PCIe", "gpu_count": c, "cpu": 28 * c, "ram": 120.0 * c,
            "region_name": "CANADA-1", "stock_available": True} for n, c in (("n3-A100x1", 1), ("n3-A100x2", 2))]


def load() -> dict:
    f = STATE / "vms.json"
    return json.loads(f.read_text()) if f.is_file() else {"next": 1, "vms": [], "deleted": [], "environments": [],
                                                           "keypairs": []}


def save(state: dict) -> None:
    (STATE / "vms.json").write_text(json.dumps(state, indent=2))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):   # method and path only (never headers: the key)
        sys.stderr.write(f"[hyperstack stand-in] {self.command} {self.path}\n")

    def reply(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def route(self, method: str) -> None:
        if not self.headers.get("api_key"):
            return self.reply(401, {"status": False, "message": "api_key header missing"})
        path = self.path.split("?", 1)[0]
        if not path.startswith("/v1/core/"):
            return self.reply(404, {"status": False, "message": f"no route {path}"})
        path = path[len("/v1/core/"):]
        with LOCK:
            st = load()
            out = self.handle_core(method, path, st)
            save(st)
        self.reply(*out)

    def handle_core(self, method: str, path: str, st: dict) -> tuple[int, dict]:
        if path == "environments":
            if method == "POST":
                b = self.body()
                st["environments"].append({"name": b["name"], "region": b["region"]})
            return 200, {"status": True, "environments": st["environments"]}
        if path == "keypairs":
            if method == "POST":
                b = self.body()
                st["keypairs"].append({"name": b["name"], "environment": {"name": b["environment_name"]},
                                       "public_key": b["public_key"]})
            return 200, {"status": True, "keypairs": st["keypairs"]}
        if path == "flavors":
            return 200, {"status": True, "data": [{"gpu": "A100-80G-PCIe", "region_name": "CANADA-1",
                                                   "flavors": FLAVORS}]}
        if path == "virtual-machines":
            if method == "GET":
                return 200, {"status": True, "instances": st["vms"]}
            b = self.body()
            vm = {"id": st["next"], "name": b["name"], "status": "ACTIVE", "floating_ip": "203.0.113.10",
                  "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                  "flavor": {"name": b.get("flavor_name")}, "environment": {"name": b.get("environment_name")},
                  "image": {"name": b.get("image_name")}, "labels": [{"label": x} for x in b.get("labels") or []]}
            st["next"] += 1
            st["vms"].append(vm)
            (STATE / f"vm-{vm['id']}.user_data").write_text(b.get("user_data") or "")
            return 200, {"status": True, "instances": [vm]}
        m = re.fullmatch(r"virtual-machines/(\d+)", path)
        if m:
            vm = next((v for v in st["vms"] if str(v["id"]) == m.group(1)), None)
            if vm is None:
                return 404, {"status": False, "message": "not found"}
            if method == "DELETE":
                st["vms"].remove(vm)
                st["deleted"].append({"id": vm["id"], "name": vm["name"]})
                return 200, {"status": True}
            return 200, {"status": True, "instance": vm}
        return 404, {"status": False, "message": f"no route {path}"}

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")


if __name__ == "__main__":
    STATE.mkdir(parents=True, exist_ok=True)
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), Handler).serve_forever()
