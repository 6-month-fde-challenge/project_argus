"""The FP8 LLM scorer served by vLLM, with dynamic micro-batching (LLD 6.3: 10 ms window, up to 64 per batch).

vLLM serves the scorer student (a sequence-classification model: 1 fraud logit + 8 reason-code logits) through its
pooling runner (`--convert classify`, `--pooler-config '{"use_activation": false}'`, so /classify returns the raw
logits in `probs`). One vLLM process serves one model: the run named by VLLM_SCORER_RUN (served model name
`argus-scorer-<run>`). The scoring API sends that run's prompts here; every other LLM run (the rollback target kept
warm, a shadow run) is scored in-process (scorer.Scorer), so a rollback never waits for vLLM to restart.

Batching: payments are scored from FastAPI's thread pool (run_in_threadpool). Each caller puts its prompt on a queue
and waits on a Future; one worker thread takes the first prompt, keeps collecting for `window_ms` (or until
`max_batch`), sends ONE /classify request with the list, and resolves every Future. Under load the GPU sees batches;
at low traffic the added latency is at most the window. A failed or late batch fails all its callers: the API then
answers 503 and the caller applies fail-open (FR-API-01) - never a made-up score.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout

import httpx
import numpy as np

log = logging.getLogger("argus.vllm_scorer")


def served_name(run: str) -> str:
    return f"argus-scorer-{run}"


class ScorerUnavailable(RuntimeError):
    """vLLM did not answer in time or answered badly: the payment gets 503 -> fail-open."""


class VllmClassifier:
    def __init__(self, url: str, run: str, num_labels: int, window_ms: float = 10.0, max_batch: int = 64,
                 timeout_s: float = 0.2, transport: httpx.BaseTransport | None = None):
        self.url, self.run, self.model = url.rstrip("/"), run, served_name(run)
        self.num_labels, self.window, self.max_batch, self.timeout = num_labels, window_ms / 1000, max_batch, timeout_s
        self.http = httpx.Client(base_url=self.url, timeout=timeout_s, transport=transport)
        self._q: queue.Queue[tuple[str, Future]] = queue.Queue()
        self._stop = threading.Event()
        self.batches = self.items = self.failures = 0
        self._worker = threading.Thread(target=self._loop, name="vllm-scorer-batcher", daemon=True)
        self._worker.start()

    # ------------------------------------------------------------------ discovery
    def serves(self) -> bool:
        """True when this vLLM is up and serves exactly this run's scorer (never score with another run's model)."""
        try:
            r = self.http.get("/v1/models", timeout=2.0)
            return r.status_code == 200 and any(m.get("id") == self.model for m in r.json().get("data", []))
        except (httpx.HTTPError, ValueError):
            return False

    # ------------------------------------------------------------------ scoring
    def classify(self, prompt: str) -> np.ndarray:
        """Raw logits for one prompt (blocks the calling thread for at most window + timeout)."""
        fut: Future = Future()
        self._q.put((prompt, fut))
        try:
            return fut.result(timeout=self.window + self.timeout + 0.05)
        except FutureTimeout as e:
            raise ScorerUnavailable("vLLM scorer timed out") from e

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                first = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            batch, deadline = [first], time.monotonic() + self.window
            while len(batch) < self.max_batch:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    batch.append(self._q.get(timeout=left))
                except queue.Empty:
                    break
            self._send(batch)

    def _send(self, batch: list[tuple[str, Future]]) -> None:
        try:
            r = self.http.post("/classify", json={"model": self.model, "input": [p for p, _ in batch],
                                                  "use_activation": False})
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            if len(data) != len(batch):
                raise ScorerUnavailable(f"vLLM returned {len(data)} results for {len(batch)} prompts")
            self.batches, self.items = self.batches + 1, self.items + len(batch)
            for (_, fut), row in zip(batch, data):
                logits = np.asarray(row["probs"], dtype=np.float32)
                if logits.shape != (self.num_labels,):
                    fut.set_exception(ScorerUnavailable(f"vLLM returned {logits.shape[0]} labels, expected {self.num_labels}"))
                else:
                    fut.set_result(logits)
        except Exception as e:  # noqa: BLE001 - every caller of this batch must be released
            self.failures += 1
            log.warning("vLLM scorer batch of %d failed: %s", len(batch), e)
            err = e if isinstance(e, ScorerUnavailable) else ScorerUnavailable(f"vLLM scorer: {e}")
            for _, fut in batch:
                if not fut.done():
                    fut.set_exception(err)

    def stats(self) -> dict:
        return {"run": self.run, "batches": self.batches, "items": self.items, "failures": self.failures,
                "mean_batch": round(self.items / self.batches, 2) if self.batches else None}

    def close(self) -> None:
        self._stop.set()
        self.http.close()
