import csv
import json
from itertools import islice

import numpy as np
import pandas as pd

from ctbot.desk import parallel, rules


def test_parallel_selection_persistence_and_pause(tmp_path, monkeypatch):
    market = "BTC/USDT"
    run = "20261220T120000Z"
    research = tmp_path / "research" / run
    research.mkdir(parents=True)
    (research / "price.md").write_text(market + " 1h")
    close = 100 + np.sin(np.arange(900))
    bars = pd.DataFrame(
        dict(open=close, high=close + 1, low=close - 1, close=close, volume=10),
        index=pd.date_range("2026-01-01", periods=len(close), freq="h", tz="UTC"),
    )
    monkeypatch.setattr(parallel.scanner, "collect", lambda *_: ({market: bars}, run))
    monkeypatch.setattr(parallel.capacity, "lower_priority", lambda: None)
    keys = list(islice(rules.candidates([market]), 30))
    monkeypatch.setattr(rules, "candidates", lambda _: iter(keys))

    def budget(_):
        return (0, "pressure") if (tmp_path / "trials.csv").exists() else (2, "ready")

    monkeypatch.setattr(parallel.capacity, "limit", budget)
    parallel.run_parallel(tmp_path, [market])
    state = json.loads((tmp_path / "parallel.json").read_text())
    assert "paused" in state["status"] and state["completed"] == 5
    monkeypatch.setattr(parallel.capacity, "limit", lambda _: (2, "ready"))
    parallel.run_parallel(tmp_path, [market])
    with (tmp_path / "trials.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len({r["id"] for r in rows}) == 15
    assert all(json.loads(r["result"])["trials"] == 30 for r in rows)
    assert all(json.loads(r["result"])["verified"] for r in rows)
    state = json.loads((tmp_path / "parallel.json").read_text())
    assert state["status"] == "exhausted" and state["screened"] == 30
    assert state["completed"] == 10
