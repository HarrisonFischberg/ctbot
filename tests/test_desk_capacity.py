import os
from types import SimpleNamespace

import pytest

from ctbot.desk import capacity


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(capacity, "_PROC", tmp_path)
    (tmp_path / "meminfo").write_text("MemAvailable: 2600000 kB\n")
    (tmp_path / "pressure").mkdir()
    monkeypatch.setattr(capacity, "_cpu_slots", lambda: 2)
    disk = SimpleNamespace(f_bavail=1_000_000, f_frsize=4096, f_favail=200_000)
    monkeypatch.setattr(os, "statvfs", lambda _: disk)
    monkeypatch.setattr(capacity.time, "time", lambda: 3600 + 300)
    snapshot = tmp_path / "paper.json"
    snapshot.touch()
    os.utime(snapshot, (3900, 3900))
    return tmp_path, disk


def test_budget_and_stale_or_missing_engine(host):
    root, disk = host
    assert capacity.limit(root) == (2, "ready")
    (root / "meminfo").write_text("MemAvailable: 1600000 kB\n")
    assert capacity.limit(root)[0] == 1
    (root / "meminfo").write_text("MemAvailable: 900000 kB\n")
    assert capacity.limit(root)[0] == 0
    (root / "meminfo").write_text("MemAvailable: 2600000 kB\n")
    os.utime(root / "paper.json", (3824, 3824))
    assert capacity.limit(root)[0] == 0
    (root / "paper.json").unlink()
    assert capacity.limit(root)[0] == 0


@pytest.mark.parametrize("minute", [59, 0, 1])
def test_reserve_hourly_close(host, minute, monkeypatch):
    root, _ = host
    now = 3600 + minute * 60
    monkeypatch.setattr(capacity.time, "time", lambda: now)
    os.utime(root / "paper.json", (now, now))
    assert capacity.limit(root)[0] == 0


def test_storage_pressure_and_kill(host):
    root, disk = host
    for field in ("f_bavail", "f_favail"):
        old = getattr(disk, field)
        setattr(disk, field, 1)
        assert capacity.limit(root)[0] == 0
        setattr(disk, field, old)
    for resource in ("io", "memory"):
        path = root / "pressure" / resource
        path.write_text("some avg10=7.50 avg60=0.50")
        assert capacity.limit(root)[0] == 0
        path.unlink()
    (root / "kill.flag").symlink_to("missing")
    assert capacity.limit(root)[0] == 0


def test_priority_and_cpu_reservation(monkeypatch):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: {1, 3}, raising=False)
    monkeypatch.setattr(os, "SCHED_IDLE", 5, raising=False)
    monkeypatch.setattr(os, "sched_getscheduler", lambda _: 0, raising=False)
    assert capacity._cpu_slots() == 1
    monkeypatch.setattr(os, "sched_getscheduler", lambda _: 5)
    assert capacity._cpu_slots() == 2
