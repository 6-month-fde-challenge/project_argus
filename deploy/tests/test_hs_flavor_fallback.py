"""hs.py: a sold-out GPU falls back to the next machine in the preference list instead of failing the run.

Before: HYPERSTACK_FLAVOR named one machine (n3-A100x1). On 2026-12-21 Hyperstack had no A100 in stock ("Not Enough
Stock of A100-80G-PCIe"), and the run had to be restarted by hand on an L40 with hand-made batch sizes. Now the
setting (or --flavor) may list several machines; the first in stock is used, and training sizes its batches for the
GPU it gets (training/configs/gpu). The Hyperstack API is a stand-in object: no network."""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path

import pytest

HYPERSTACK = Path(__file__).resolve().parents[1] / "hyperstack"


@pytest.fixture
def hs():
    spec = importlib.util.spec_from_file_location("hs_flavor_under_test", HYPERSTACK / "hs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Stock:
    def __init__(self, stock: dict):
        self.stock, self.asked = stock, 0

    def flavors(self, region):
        self.asked += 1
        return [{"name": n, "gpu": "x", "gpu_count": 1, "stock_available": s} for n, s in self.stock.items()]


def test_a_sold_out_a100_falls_back_to_the_next_gpu_in_stock(hs):
    api = Stock({"n3-A100x1": False, "n3-H100x1": False, "n3-L40x1": True})
    assert hs.pick_flavor(api, "CANADA-1", "n3-A100x1,n3-H100x1,n3-L40x1") == "n3-L40x1"
    assert hs.pick_flavor(Stock({"n3-A100x1": True, "n3-L40x1": True}), "CANADA-1", hs.DEFAULT_FLAVORS) == "n3-A100x1"


def test_one_named_machine_is_used_as_given(hs):
    api = Stock({})
    assert hs.pick_flavor(api, "CANADA-1", "n3-A100x2") == "n3-A100x2" and api.asked == 0   # no stock lookup


def test_nothing_in_stock_stops_before_a_vm_exists(hs):
    with pytest.raises(SystemExit, match="none of n3-A100x1, n3-L40x1 is in stock"):
        hs.pick_flavor(Stock({"n3-A100x1": False, "n3-L40x1": False}), "CANADA-1", "n3-A100x1,n3-L40x1")


def test_the_default_is_a_list_of_gpus_and_lists_are_accepted(hs):
    assert hs.DEFAULT_FLAVORS.split(",")[0] == "n3-A100x1" and "n3-L40x1" in hs.DEFAULT_FLAVORS
    assert hs.flavor_arg("n3-A100x1,n3-L40x1") == "n3-A100x1,n3-L40x1"
    for bad in ("n3-A100x1,", ",n3-L40x1", "n3-A100x1;id", "n3 A100x1,n3-L40x1"):
        with pytest.raises(argparse.ArgumentTypeError):
            hs.flavor_arg(bad)


def test_the_console_may_choose_gpus_other_than_the_a100():
    tf = (Path(__file__).resolve().parents[1] / "terraform" / "variables.tf").read_text(encoding="utf-8")
    assert '"n3-L40x1"' in tf and '"n3-H100x1"' in tf
