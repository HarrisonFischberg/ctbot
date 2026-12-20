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
