from itertools import islice

import numpy as np
import pandas as pd
import pytest

from ctbot.desk.rules import FAMILIES, candidates, target


def test_catalog_unique_repeatable_and_diverse():
    markets = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
    first = list(islice(candidates(markets), 5))
    assert first == list(islice(candidates(markets + markets), 5))
    assert len({strategy.split("_")[0] for _, strategy, _ in first}) == 5
    assert set(m for m, _, _ in first) == set(markets)
    universe = list(candidates(markets))
    assert len(set(universe)) == len(universe) == len(FAMILIES) * 237 * len(markets)
    assert not {"dip", "breakout"}.intersection(FAMILIES)


def test_all_families_use_only_closed_bars_and_match_live_history():
    rng = np.random.default_rng(123)
    close = 100 + rng.normal(size=420).cumsum()
    opening = close - rng.normal(size=len(close))
    bars = pd.DataFrame(
        dict(
            open=opening,
            high=np.maximum(opening, close) + 1,
            low=np.minimum(opening, close) - 1,
            close=close,
            volume=rng.uniform(0, 1000, size=len(close)),
        ),
        index=pd.date_range("2026-01-01", periods=len(close), freq="h", tz="UTC"),
    )
    for name in FAMILIES:
        card = dict(strategy=name, window=240)
        signals = target(bars, card)
        assert signals.dtype == bool and signals.index.equals(bars.index)
        assert not signals.iloc[:240].any()
        assert signals.iloc[:300].equals(target(bars.iloc[:300], card)), name
        assert signals.tail(9).equals(target(bars.tail(250), card).tail(9)), name


def test_known_signals_and_invalid_inputs():
    bars = pd.DataFrame(dict(close=[10, 11, 9, 10, 12], volume=[2, 2, 2, 2, 3]))
    assert target(bars, dict(strategy="momentum", window=4)).tolist() == [False] * 4 + [True]
    assert not target(bars, dict(strategy="discount", window=4)).any()
    for name, window in [("unknown", 4), ("momentum", 241), ("momentum", True)]:
        with pytest.raises(ValueError):
            target(bars, dict(strategy=name, window=window))
