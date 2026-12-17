"""The explainer as the API builds it at start-up, from a real serving data folder (no vLLM call is made)."""
from __future__ import annotations

import gzip
import json

from argus_api.explainer import Explainer, gold_train


def write_gold(root, rows):
    folder = root / "training" / "gold" / "train"
    folder.mkdir(parents=True)
    with gzip.open(folder / "part-00000.jsonl.gz", "wt", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


def gold(i, codes, text):
    return {"transaction_id": f"T{i:04d}", "prompt": "p", "target": {"reason_codes": codes, "explanation": text}}


def test_the_api_builds_its_explainer_guard_from_the_serving_data(tmp_path):
    """The API crashed at start-up: the explainer still called argus_ft.data.load_gold, removed from the training code."""
    write_gold(tmp_path, [gold(1, ["R05_AMOUNT_SPIKE"], "Amount is 6.2x the customer's average"),
                          gold(2, ["R02_NEW_DEVICE"], "First payment from this device"),
                          gold(3, ["R09_NIGHT"], "Held out: the latest row")])
    e = Explainer("http://explainer:8000", str(tmp_path), val_rows=1, max_tokens=64)
    assert set(e.guard.templates) == {"R05_AMOUNT_SPIKE", "R02_NEW_DEVICE"}        # the held-out row is not learned
    assert e.template(["R02_NEW_DEVICE"]).startswith("First payment from this device")
    assert [r["transaction_id"] for r in gold_train(str(tmp_path), 0)] == ["T0001", "T0002", "T0003"]
