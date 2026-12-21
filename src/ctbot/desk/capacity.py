"""Backtests yield to trading. Recheck before dispatching each chunk of work."""

import os
import subprocess
import time
from pathlib import Path

from .risk import killed

_PROC = Path("/proc")
_MIB = 1024**2


def lower_priority() -> None:
    """Run only in the research process, before starting any children."""
    # Avoid NumPy creating a second pool for every worker.
    for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[variable] = "1"
    try:
        os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    except (AttributeError, OSError):
        os.nice(19)
    try:
        subprocess.run(
            ["ionice", "-c", "3", "-p", str(os.getpid())],
            timeout=3,
            check=False,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass  # Optional on kernels without I/O priorities.


def _cpu_slots() -> int:
    cpus = (
        len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    )
    if hasattr(os, "SCHED_IDLE") and os.sched_getscheduler(0) == os.SCHED_IDLE:
        return cpus
    return max(1, cpus - 1)


def _pressure(resource: str) -> float:
    """Percent of the last ten seconds with at least one task stalled."""
    try:
        data = (_PROC / "pressure" / resource).read_text()
    except FileNotFoundError:
        return 0.0  # PSI is optional. Memory and disk checks still apply.
    return float(data.split("some avg10=")[1].split()[0])


def _available_mib() -> int:
    for line in (_PROC / "meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise ValueError("missing MemAvailable")


def limit(root: Path) -> tuple[int, str]:
    """Linux host budget. Return zero on missing telemetry or stale execution."""
    try:
        if killed(root):
            return 0, "kill switch"
        now = time.time()
        if int(now // 60) % 60 in (59, 0, 1):
            return 0, "hourly paper execution window"
        try:
            modified = (root / "paper.json").stat().st_mtime
        except FileNotFoundError:
            return 0, "waiting for paper engine"
        if not 0 <= time.time() - modified <= 75:
            return 0, "stale paper snapshot"
        fs = os.statvfs(root)
        if fs.f_bavail * fs.f_frsize < 2048 * _MIB or fs.f_favail < 50_000:
            return 0, "low disk space or inodes"
        slots = (_available_mib() - 1024) // 384
        if slots <= 0 or _pressure("memory") >= 1:
            return 0, "memory pressure"
        if _pressure("io") >= 5:
            return 0, "I/O pressure"
        # Global CPU load includes our workers. Idle scheduling lets trading
        # preempt them without repeatedly stopping and starting the pool.
        return min(_cpu_slots(), slots), "ready"
    except (OSError, ValueError, IndexError):
        return 0, "capacity telemetry unavailable"
