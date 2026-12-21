import csv

import pandas as pd
import pytest

from ctbot.desk import engine


TIME = pd.Timestamp("2026-01-01T05:00Z")
MARKET = "BTC/USDT"
CARD = dict(id="one", market=MARKET, window=2, strategy="breakout", stop=0.02)
BARS = {
    MARKET: pd.DataFrame(
        {"close": [98, 99, 100, 1]}, index=pd.date_range(end=TIME, periods=4, freq="h")
    )
}


def enter(root, allow=True):
    state = engine._load(root, 10000)
    engine._open(root, state, TIME, BARS, {MARKET: 100}, [dict(card=CARD, drawdown=0.04)], allow)
    return state


def test_stop_and_fees(tmp_path):
    state = enter(tmp_path)
    assert state["positions"]["one"]["stop"] == pytest.approx(100.1 * 0.98)
    engine._tick(tmp_path, state, TIME, {MARKET: dict(low=95, open=100, close=110)})
    buy, sell = state["fills"]
    assert buy["price"] == pytest.approx(100.1)
    assert sell["price"] == pytest.approx(100.1 * 0.98 * 0.999)
    assert sell["fees"] == pytest.approx(sell["price"] * sell["size"] * 0.001)
    assert not state["positions"]
    assert 9950 <= state["cash"] < 10000


def test_recovery_and_kill(tmp_path):
    state = enter(tmp_path)
    engine._save(tmp_path, state)
    (tmp_path / "kill.flag").touch()
    engine.run(tmp_path, [MARKET], 5000)
    engine.run(tmp_path, [MARKET], 5000)
    restored = engine._load(tmp_path, 5000)
    assert not restored["positions"] and restored["capital"] == 10000
    with (tmp_path / "trades.csv").open() as source:
        assert [r["side"] for r in csv.DictReader(source)] == ["BUY", "SELL"]


def test_no_stale_or_vetoed_entries(tmp_path):
    assert not enter(tmp_path, False)["fills"]
    (tmp_path / "drawdown.flag").touch()
    assert not enter(tmp_path)["fills"]


def test_revoked_approval_closes(tmp_path):
    state = enter(tmp_path)
    engine._open(tmp_path, state, TIME + pd.Timedelta(hours=1), BARS, {MARKET: 101}, [], True)
    assert not state["positions"]
    assert state["fills"][-1]["price"] == pytest.approx(101 * 0.999)


def test_replay_missed_stop_once(tmp_path, monkeypatch):
    from ctbot.desk import lead, scanner

    state = enter(tmp_path)
    stamp = TIME + pd.Timedelta(hours=2)

    def history(market, hours):
        frame = pd.DataFrame(
            dict(open=100.0, low=99.0, close=100.0),
            index=pd.date_range(end=stamp, periods=hours + 1, freq="h")[:-1],
        )
        frame.loc[TIME, "low"] = 90
        return frame

    monkeypatch.setattr(scanner, "history", history)
    monkeypatch.setattr(lead, "approved", lambda root: [])
    rows = {MARKET: dict(open=100, close=99, low=98)}
    engine._advance(tmp_path, state, stamp, rows)
    state = engine._load(tmp_path, 10000)
    engine._advance(tmp_path, state, stamp, rows)
    assert len(state["fills"]) == 2
    assert state["fills"][-1]["reason"] == "protective stop"


def test_quiet_market_refreshes_entire_batch():
    import asyncio

    class Feed:
        async def watch_ohlcv(self, market, interval):
            if market == "SOL/USDT":
                await asyncio.Event().wait()
            return ["websocket"]

        async def fetch_ohlcv(self, market, interval, limit):
            assert interval == "1h" and limit == 1
            return [market]

    markets = ["BTC/USDT", "SOL/USDT"]
    assert asyncio.run(engine._candles(Feed(), markets, timeout=0.01)) == [[m] for m in markets]
    assert asyncio.run(engine._candles(Feed(), markets[:1])) == [["websocket"]]
