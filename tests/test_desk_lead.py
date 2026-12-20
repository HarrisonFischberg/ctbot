import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ctbot.desk import agents, lead

MARKET = "BTC/USDT"


def test_hunt_to_verified_approval(tmp_path, monkeypatch):
    note = tmp_path / "research/20261201T000000Z/price.md"
    note.parent.mkdir(parents=True)
    note.write_text("BTC/USDT spot OHLCV 1h 2026-12-01")
    close = np.tile([100, 100, 96, 100, 100, 95], 300).astype(float)
    opening = np.roll(close, 1)
    bars = pd.DataFrame(
        dict(
            open=opening,
            high=np.maximum(close, opening),
            low=np.minimum(close, opening),
            close=close,
            volume=1,
        ),
        index=pd.date_range("2022-01-01", periods=len(close), freq="h", tz="UTC"),
    )
    idea = dict(
        market=MARKET,
        strategy="dip",
        window=2,
        stop=0.02,
        evidence="research/20261201T000000Z/price.md",
    )
    monkeypatch.setattr(
        lead.scanner,
        "scan",
        lambda *_: ({MARKET: bars}, [idea, dict(idea, evidence="NOT VERIFIED")]),
    )
    lead.hunt(tmp_path, [MARKET])
    assert "return to research" in (tmp_path / "jobs.md").read_text()
    (verdict,) = lead.approved(tmp_path)
    assert MARKET in lead.brief(tmp_path)
    file = tmp_path / "verdicts" / (verdict["card"]["id"] + ".json")
    file.write_text(json.dumps(dict(verdict, drawdown=0.09)))
    assert not lead.approved(tmp_path)
    file.write_text("{")
    assert not lead.approved(tmp_path)
    with lead.exclusive(tmp_path, "engine"), pytest.raises(SystemExit):
        with lead.exclusive(tmp_path, "engine"):
            pytest.fail("duplicate writer")


def test_advice_cannot_trade(tmp_path, monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    (tmp_path / "research").mkdir()
    (tmp_path / "research/map.md").write_text("No data")
    (tmp_path / "jobs.md").write_text("waiting")
    calls = []

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(content=[SimpleNamespace(text="PASS")], usage={})

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    agents.consult(tmp_path, "Check results", client)
    assert len(calls) == 3 and not lead.approved(tmp_path)
    assert "PASS" in (tmp_path / "advisory.md").read_text()


def test_brief_alerts(tmp_path):
    (tmp_path / "kill.flag").touch()
    (tmp_path / "risk.log").write_text("BLOCK loss")
    (tmp_path / "paper.json").write_text(
        json.dumps(dict(capital=100, equity=97, positions={}, fills=[{}]))
    )
    brief = lead.brief(tmp_path)
    for s in ("HALTED", "BLOCK loss", "P&L -3.00", "mismatch"):
        assert s in brief
