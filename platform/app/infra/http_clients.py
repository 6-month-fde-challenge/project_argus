"""HTTP adapters for the neighbouring services. The scoring tokens stay here: the browser never sees them."""
from __future__ import annotations

import httpx

from ..core.config import Settings
from ..core.errors import UpstreamError


class _Client:
    name = "service"

    def __init__(self, base_url: str, timeout: float = 30.0, headers: dict | None = None):
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout, headers=headers or {})

    async def request(self, method: str, path: str, *, expect_json: bool = True, **kw):
        try:
            resp = await self.http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise UpstreamError(f"{self.name} is not reachable ({type(e).__name__}); is it running?") from e
        if expect_json:
            try:
                return resp.status_code, resp.json()
            except ValueError:
                return resp.status_code, {"error": "UPSTREAM_BAD_RESPONSE", "message": resp.text[:300]}
        return resp.status_code, resp.text

    async def up(self, path: str, timeout: float = 2.0) -> bool:
        try:
            return (await self.http.get(path, timeout=timeout)).status_code < 500
        except httpx.HTTPError:
            return False


class ScoringClient(_Client):
    """The Fraud Model API (scoring_api): scoring with the service token, admin with the admin token."""
    name = "scoring API"

    def __init__(self, s: Settings):
        super().__init__(s.scoring_url, timeout=60.0)
        self.service = {"Authorization": f"Bearer {s.scoring_token}"}
        self.admin = {"Authorization": f"Bearer {s.scoring_admin_token}"}

    async def score(self, body: dict):
        return await self.request("POST", "/v1/fraud/score", json=body, headers=self.service)

    async def health(self):
        return await self.request("GET", "/v1/health")

    async def admin_call(self, method: str, path: str, body: dict | None = None):
        return await self.request(method, f"/admin/v1/{path}", json=body, headers=self.admin)


class MlflowClient(_Client):
    """MLflow REST API 2.0 (tracking + model registry)."""
    name = "MLflow"

    def __init__(self, s: Settings):
        super().__init__(s.mlflow_url)

    async def _json(self, method: str, path: str, **kw) -> dict:
        status, body = await self.request(method, f"/api/2.0/mlflow/{path}", **kw)
        if status >= 400:
            raise UpstreamError(f"MLflow {path}: {body.get('message', body) if isinstance(body, dict) else body}")
        return body

    async def registered_models(self) -> list[dict]:
        return (await self._json("GET", "registered-models/search", params={"max_results": 100})).get("registered_models", [])

    async def model_versions(self, name: str) -> list[dict]:
        return (await self._json("GET", "model-versions/search", params={"filter": f"name='{name}'"})).get("model_versions", [])

    async def model_version(self, name: str, version: str) -> dict:
        return (await self._json("GET", "model-versions/get", params={"name": name, "version": version}))["model_version"]

    async def run_name(self, run_id: str) -> str | None:
        status, body = await self.request("GET", "/api/2.0/mlflow/runs/get", params={"run_id": run_id})
        return ((body.get("run") or {}).get("info") or {}).get("run_name") if status == 200 else None

    async def set_alias(self, name: str, alias: str, version: str) -> None:
        """MLflow 2.3+ aliases (the successor of stages): "production" marks the version that serves payments."""
        await self._json("POST", "registered-models/alias", json={"name": name, "alias": alias, "version": version})

    async def set_version_tag(self, name: str, version: str, key: str, value: str) -> None:
        await self._json("POST", "model-versions/set-tag", json={"name": name, "version": version, "key": key,
                                                                 "value": value})

    async def experiment(self, name: str) -> dict | None:
        status, body = await self.request("GET", "/api/2.0/mlflow/experiments/get-by-name", params={"experiment_name": name})
        return body.get("experiment") if status == 200 else None

    async def runs(self, experiment_id: str) -> list[dict]:
        body = await self._json("POST", "runs/search", json={"experiment_ids": [experiment_id], "max_results": 200,
                                                              "order_by": ["attributes.start_time DESC"]})
        return body.get("runs", [])


class StreamClient(_Client):
    """The stream service (Kinesis -> Fraud Model API -> actions): analytics reads, traffic control with the key."""
    name = "stream service"

    def __init__(self, s: Settings):
        super().__init__(s.stream_url, timeout=15.0)
        self.control = {"X-Control-Key": s.stream_control_key}

    async def get(self, path: str, **params):  # reads carry transaction data: the key is required for them too
        return await self.request("GET", f"/live/api/{path}", params=params or None, headers=self.control)

    async def control_call(self, path: str, body: dict):
        return await self.request("POST", f"/live/api/{path}", json=body, headers=self.control)


class ExplainerClient(_Client):
    name = "vLLM explainer"

    def __init__(self, s: Settings):
        super().__init__(s.explainer_url, timeout=5.0)
