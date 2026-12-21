import pandas as pd
import pytest

from ctbot.desk import scanner


def test_history_paginates_only_closed_hourly_bars(monkeypatch):
    calls = []

    class Spot:
        def fetch_ohlcv(self, market, interval, since, limit):
            calls.append(limit)
            return [[since + i * 3600000, 1, 2, 1, 2, 1] for i in range(limit)]

    monkeypatch.setattr(scanner, "_client", Spot)
    bars = scanner.history("BTC/USDT", 1002)
    assert calls == [1000, 2]
    assert bars.index[-1] + pd.Timedelta(hours=1) <= pd.Timestamp.now(tz="UTC")
    assert bars.index.is_unique and bars.index.is_monotonic_increasing
    monkeypatch.setattr(Spot, "fetch_ohlcv", lambda *a, **kw: [])
    with pytest.raises(ValueError):
        scanner.history("BTC/USDT", 2)


def test_scan_keeps_evidence_and_marks_outages(monkeypatch, tmp_path):
    def outage(*args):
        raise RuntimeError("untrusted response text")

    bars = pd.DataFrame(
        {**dict.fromkeys(["open", "high", "low", "close"], range(100, 130)), "volume": 1},
        index=pd.date_range("2024-01-01", periods=30, freq="h", tz="UTC"),
    )
    monkeypatch.setattr(scanner, "history", lambda m: bars if m == "BTC/USDT" else outage())
    monkeypatch.setattr(scanner, "_headlines", outage)
    monkeypatch.setattr(scanner, "_book", lambda m: (1, 3, -0.5))
    monkeypatch.setattr(scanner, "_derivatives", lambda m: (0.001, 20))
    frames, ideas = scanner.scan(tmp_path, ["BTC/USDT", "ETH/USDT"])
    assert list(frames) == ["BTC/USDT"]
    assert len({(i["market"], i["window"], i["strategy"]) for i in ideas}) == 5
    folder = (tmp_path / ideas[0]["evidence"].split()[0]).parent
    assert "NOT VERIFIED" in (folder / "news.md").read_text()
    assert "open interest 20" in (folder / "funding.md").read_text()
    summary = (folder / "map.md").read_text()
    assert "BTC/USDT trending" in summary and "depth leans against" in summary
    assert "ETH/USDT" in summary and "NOT VERIFIED" in summary
    assert "untrusted" not in summary
