from pathlib import Path

from ctbot.dashboard.state import _desk_reports


def test_desk_summary_is_bounded_and_allowlisted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert _desk_reports() == {}
    reports = Path("reports")
    reports.mkdir()
    (reports / "brief.md").write_text("<b>Paper only</b>")
    (reports / "jobs.md").write_text("x" * 50000)
    (reports / "paper.json").write_text("private")
    assert _desk_reports() == {"brief": "<b>Paper only</b>", "jobs": "x" * 32768 + "… [truncated]"}


def test_desk_skips_links(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reports = Path("reports")
    reports.mkdir()
    Path("private").write_text("private")
    (reports / "jobs.md").symlink_to("../private")
    assert _desk_reports() == {}
    reports.rename("other")
    Path("other/brief.md").write_text("private")
    reports.symlink_to("other")
    assert _desk_reports() == {}


def test_desk_paper_state_and_readonly_alerts(tmp_path):
    import json
    import os
    import time

    reports = tmp_path / "reports"
    (reports / "research").mkdir(parents=True)
    market = "BTC/USDT"
    position = dict(market=market, size=1, mark=120, stop=90, internal="private")
    fill = dict(time="2026-01-01", market=market, side="BUY", fees=1, size=1, reason="approved")
    book = dict(
        capital=1000,
        equity=1020,
        cash=900,
        peak=1050,
        day_start=1010,
        bar="2026-01-02T01:00:00+00:00",
        positions={"dip": position},
        fills=[dict(fill, price=i, internal="private") for i in range(12)],
    )
    paper = reports / "paper.json"
    paper.write_text(json.dumps(book))
    os.utime(paper, (time.time() - 120, time.time() - 120))
    (reports / "drawdown.flag").write_text("private")
    (reports / "risk.log").write_text("2026-01-01 BLOCK BTC/USDT position limit\n")
    (reports / "engine.log").write_text("2026-01-02 Timeout private, reconnect in 2s\n")
    (reports / "research/map.md").write_text("# Header\nBTC/USDT ranging (+1%)\n- private")
    state = _desk_reports()
    assert state["age_s"] >= 120 and state["equity"] == 1020
    assert state["positions"][0]["id"] == "dip"
    assert [row["price"] for row in state["fills"]] == list(range(11, 1, -1))
    assert state["halted"] == ["drawdown.flag"]
    assert len(state["alerts"]) == 2
    assert state["markets"] == ["BTC/USDT ranging (+1%)"] and state["scan_at"]
    assert "private" not in json.dumps(state)
    paper.write_text(json.dumps(dict(book, peak=float("inf"))))
    assert "age_s" not in _desk_reports()


def test_desk_rejects_indirect_reports(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (tmp_path / "map.md").write_text("BTC/USDT trending")
    (reports / "research").symlink_to(tmp_path)
    (tmp_path / "risk.log").write_text("2026-01-01 BLOCK private")
    (reports / "risk.log").symlink_to(tmp_path / "risk.log")
    assert _desk_reports() == {}


def test_desk_discovery_results(tmp_path):
    import json

    reports = tmp_path / "reports"
    reports.mkdir()
    file = reports / "discovery.json"
    row = dict(market="BTC/USDT", strategy="dip", window=12, trades=70, passed=False,
               reason="under 100 trades", net_return=-0.05, drawdown=0.1, t_stat=-2.0,
               dsr=0, internal="private")
    batch = dict(updated_at="2026-12-21T01:01:00+00:00", tested=100, passed=1,
                 exhausted=False, results=[row], secret="private")
    file.write_text(json.dumps(batch))
    summary = _desk_reports()["discovery"]
    assert summary["tested"] == 100 and summary["passed"] == 1
    assert summary["results"][0]["net_return"] == -0.05
    assert "private" not in json.dumps(summary)
    file.write_text(json.dumps(dict(batch, passed=101)))
    assert _desk_reports() == {}
    file.write_text(json.dumps(dict(batch, results=[dict(row, dsr=float("nan"))])))
    assert _desk_reports() == {}


def test_parallel_research_progress(tmp_path):
    import json

    reports = tmp_path / "reports"
    reports.mkdir()
    file = reports / "parallel.json"
    base = dict(started_at="2026-12-21T01:01:00+00:00", updated_at="2026-12-21T01:03:00+00:00",
                workers=2, screened=1500, completed=600, per_minute=300.0, status="running")
    file.write_text(json.dumps(dict(base, internal="private")))
    assert _desk_reports()["parallel"] == base
    for status in ("paused · memory pressure", "exhausted"):
        file.write_text(json.dumps(dict(base, workers=0, status=status)))
        assert _desk_reports()["parallel"]["status"] == status
    for bad in (dict(workers=-1), dict(screened=True), dict(per_minute=float("inf")),
                dict(updated_at="bad"), dict(status=None)):
        file.write_text(json.dumps({**base, **bad}))
        assert _desk_reports() == {}
    file.unlink()
    (tmp_path / "private").write_text(json.dumps(base))
    file.symlink_to(tmp_path / "private")
    assert _desk_reports() == {}
