import csv
import json

import numpy as np
import pandas as pd

from ctbot.desk import discovery, lead, scanner


def candles():
    rng = np.random.default_rng(127)
    close = 100 + rng.normal(0, 0.25, 2400).cumsum()
    opening = np.roll(close, 1)
    opening[0] = close[0]
    return pd.DataFrame(
        dict(
            open=opening,
            high=np.maximum(close, opening) + 1,
            low=np.minimum(close, opening) - 1,
            close=close,
            volume=rng.uniform(50, 100, len(close)),
        ),
        index=pd.date_range("2026-01-01", periods=len(close), freq="h", tz="UTC"),
    )


def test_no_holdout_selection_or_recycling(tmp_path):
    bars = candles()
    first = discovery.select(tmp_path, {"BTC/USDT": bars}, "one")
    changed = bars.copy()
    changed.iloc[1680:] *= 10
    other = tmp_path / "independent"
    other.mkdir()
    assert first == discovery.select(other, {"BTC/USDT": changed}, "two")
    second = discovery.select(tmp_path, {"BTC/USDT": bars}, "three")
    assert len(first) == len(second) == 5 and not set(first).intersection(second)
    assert len(discovery.attempted(tmp_path)) == 20


def test_two_hunts_count_every_screen(tmp_path, monkeypatch):
    bars = candles()
    monkeypatch.setattr(scanner, "history", lambda m: bars)
    monkeypatch.setattr(scanner, "_headlines", lambda now: "headline")
    monkeypatch.setattr(scanner, "_derivatives", lambda m: (0.001, 20))
    monkeypatch.setattr(scanner, "_book", lambda m: (1, 3, -0.5))
    for run in [1, 2]:
        lead.hunt(tmp_path, ["BTC/USDT", "ETH/USDT", "SOL/USDT"])
        status = json.loads((tmp_path / "discovery.json").read_text())
        assert status["tested"] == 5 * run and len(status["results"]) == 5
        assert not status["exhausted"]
        with (tmp_path / "trials.csv").open() as f:
            rows = list(csv.DictReader(f))
        assert len(set(r["id"] for r in rows)) == 5 * run
        for row in rows[-5:]:
            verdict = json.loads(row["result"])
            assert verdict["verified"] and verdict["trials"] == 10 * run
            assert verdict["card"]["stop"] == 0.02
    assert not lead.approved(tmp_path)


def test_cache_does_not_bridge_missing_hours(tmp_path):
    path = tmp_path / "cache.csv"
    frame = candles()
    scanner._retain_history(path, frame.iloc[:100])
    extended = scanner._retain_history(path, frame.iloc[90:120])
    assert len(extended) == 120 and extended.index.is_unique
    assert len(scanner._retain_history(path, frame.iloc[125:150])) == 25


def test_verified_new_rule_automatically_reaches_paper_risk(tmp_path, monkeypatch):
    from ctbot.desk import engine

    market = "BTC/USDT"
    bars = candles()
    close = np.tile([100.0, 97.0, 100.0, 96.0], 600)
    close[1800] = 94.0
    bars["close"] = close
    bars["open"] = bars.close.shift().fillna(100.0)
    bars["high"] = bars[["open", "close"]].max(axis=1)
    bars["low"] = bars[["open", "close"]].min(axis=1)
    bars["volume"] = 1.0
    note = tmp_path / "research/20261201T000000Z/price.md"
    note.parent.mkdir(parents=True)
    note.write_text("BTC/USDT spot OHLCV 1h 2026-12-01")
    idea = dict(
        market=market,
        strategy="discount",
        window=4,
        stop=0.02,
        evidence="research/20261201T000000Z/price.md",
    )
    monkeypatch.setattr(scanner, "scan", lambda *_: ({market: bars}, [idea]))
    lead.hunt(tmp_path, [market])
    approved = lead.approved(tmp_path)
    assert len(approved) == 1 and approved[0]["drawdown"] > 0
    stamp = bars.index[-1] + pd.Timedelta(hours=1)
    state = engine._load(tmp_path, 10000.0)
    engine._open(tmp_path, state, stamp, {market: bars}, {market: 96.0}, approved, True)
    assert state["fills"][0]["side"] == "BUY"
    position = next(iter(state["positions"].values()))
    assert position["stop"] == state["fills"][0]["price"] * 0.98
    assert "ALLOW" in (tmp_path / "risk.log").read_text()
