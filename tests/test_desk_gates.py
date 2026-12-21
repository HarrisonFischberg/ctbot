import csv
import json

import numpy as np
import pandas as pd
import pytest

from ctbot.desk import gates

CARD = dict(
    id="btc-dip",
    market="BTC/USDT",
    strategy="dip",
    window=2,
    stop=0.02,
    evidence="research/price.md",
)


def candles():
    close = np.tile([100, 100, 96, 100, 100, 95], 300).astype(float)
    opening = np.roll(close, 1)
    return pd.DataFrame(
        dict(
            open=opening,
            high=np.maximum(close, opening),
            low=np.minimum(close, opening),
            close=close,
            volume=1,
        ),
        index=pd.date_range("2022-01-01", periods=len(close), freq="h", tz="UTC"),
    )


def test_gate_and_frozen_holdout(tmp_path):
    bars = candles()
    result = gates.evaluate(tmp_path, CARD, bars, planned_trials=12)
    assert result["passed"] and result["trades"] == 180
    assert result["holdout"] == str(bars.index[1260])
    assert result["trials"] == 12 and result["dsr"] > 0.95
    assert gates.verified(tmp_path, result)
    assert not gates.verified(tmp_path, dict(result, drawdown=0.09))
    assert json.loads((tmp_path / "verdicts/btc-dip.json").read_text()) == result
    assert gates.evaluate(tmp_path, dict(CARD, id="retry"), bars.iloc[:-1]) == result
    with (tmp_path / "trials.csv").open() as stream:
        assert len(list(csv.DictReader(stream))) == 1


def test_gap_and_transaction_costs():
    bars = candles().iloc[:3].copy()
    bars["open"] = [100, 100, 90]
    bars["low"] = [100, 99, 89]
    trades, net, dd = gates._simulate(bars, [True, True, True], 0.02, 1, 3)
    assert len(trades) == 1
    assert net == pytest.approx(90 * 0.999**2 / (100 * 1.001**2) - 1)
    assert dd == pytest.approx(-net)


def test_kills(tmp_path, monkeypatch):
    bars = candles()
    result = gates.evaluate(tmp_path, CARD, bars.iloc[:300])
    assert not result["passed"] and "under 100" in result["reason"]
    result = gates.evaluate(tmp_path, dict(CARD, id="gap", window=3), bars.drop(bars.index[10]))
    assert not result["verified"] and "consecutive" in result["reason"]
    monkeypatch.setattr(gates, "target", lambda frame, _: frame.close.shift(-1) < 99)
    result = gates.evaluate(tmp_path, dict(CARD, id="leak", window=4), bars)
    assert not result["passed"] and "lookahead" in result["reason"]
