"""Single-use chronological trials for fixed, long-only hourly paper rules."""

import csv
import hashlib
import json
import math
import os
import re
from array import array
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd

from ctbot.research.lab import deflated_sharpe

from .risk import FEE, MAX_DRAWDOWN, SLIPPAGE as SLIP
from .rules import target


def _simulate(bars, signals, stop, start, end):
    """One unlevered unit of equity. Mark to market and liquidate at window end."""
    equity = peak = 1.0
    drawdown = units = cost = floor = 0.0
    trades = []
    for i, (opening, low, close) in enumerate(
        bars[["open", "low", "close"]].iloc[start:end].to_numpy(), start
    ):
        long = i > 0 and signals[i - 1]
        if not units and long:
            fill = opening * (1 + SLIP)
            floor = fill * (1 - stop)
            cost = fill * (1 + FEE)
            units = equity / cost
        if not units:
            continue
        if not long or low <= floor or i == end - 1:
            price = opening if not long else min(opening, floor) if low <= floor else close
            proceeds = price * (1 - SLIP) * (1 - FEE)
            trades.append(float(proceeds / cost - 1))
            equity = units * proceeds
            units = 0
        else:
            equity = units * close
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
    return trades, float(equity - 1), float(drawdown)


def _measure(bars, card, split):
    signals = target(bars.copy(), card)
    if not signals.index.equals(bars.index) or signals.isna().any() or signals.dtype != bool:
        raise ValueError("unaligned or missing signals")
    # A later price must not change earlier decisions. Include the exact split.
    for cut in (split, (len(bars) + split) // 2, len(bars) - 1):
        if not signals.iloc[:cut].equals(target(bars.iloc[:cut].copy(), card)):
            raise ValueError("lookahead detected")
    args = bars, signals.to_numpy(), card["stop"]
    _, training, _ = _simulate(*args, 0, split)
    returns, net, dd = _simulate(*args, split, len(bars))
    n = len(returns)
    sd = float(np.std(returns, ddof=1)) if n > 1 else 0
    sr = float(np.mean(returns) / sd) if sd else 0
    return dict(
        training_return=training,
        net_return=net,
        drawdown=dd,
        trades=n,
        sharpe=sr,
        t_stat=sr * math.sqrt(n),
        returns=returns,
    )


def _check(bars, card):
    if not card.get("evidence", "").strip() or card["evidence"].strip() == "NOT VERIFIED":
        raise ValueError("missing evidence")
    if not 0 < card["stop"] < 1 or len(bars) < max(10, card["window"] * 2):
        raise ValueError("invalid stop or insufficient history")
    idx = bars.index
    if (
        not isinstance(idx, pd.DatetimeIndex)
        or idx.tz is None
        or not (idx[1:] - idx[:-1] == pd.Timedelta(hours=1)).all()
    ):
        raise ValueError("expected consecutive timezone-aware hourly bars")
    data = bars[["open", "high", "low", "close", "volume"]]
    if (
        not np.isfinite(data.to_numpy()).all()
        or (data.volume < 0).any()
        or (data.low <= 0).any()
        or (data.low > np.minimum(data.open, data.close)).any()
        or (data.high < np.maximum(data.open, data.close)).any()
    ):
        raise ValueError("invalid OHLCV")


def _publish(root, result):
    folder = root / "verdicts"
    folder.mkdir(exist_ok=True)
    name = result["card"]["id"]
    label = "PASS" if result["passed"] else "KILL"
    details = json.dumps(result, indent=2, allow_nan=False)
    (folder / f"{name}.md").write_text(
        f"# {name} — {label}\n\n{result['reason']}\n\n"
        "Fixed watchlist. Survivorship outside the supplied markets is unverified. "
        "Sharpe uses net trade returns. Drawdown uses bar closes and exits.\n\n"
        f"```json\n{details}\n```\n"
    )
    tmp = folder / f"{name}.tmp"
    tmp.write_text(details)
    tmp.replace(folder / f"{name}.json")
    return result


def prepare(root: Path, frames: dict[str, pd.DataFrame]) -> dict[str, Path]:
    """Persist each immutable input once, before launching workers."""
    folder = root / "snapshots"
    folder.mkdir(parents=True, exist_ok=True)
    paths = {}
    for market, bars in frames.items():
        payload = bars.to_csv().encode()
        path = folder / (hashlib.sha256(payload).hexdigest() + ".csv")
        if not path.exists():
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(payload)
            tmp.replace(path)
        paths[market] = path
    return paths


def _read(path):
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != path.stem:
        raise ValueError("snapshot mismatch")
    # Independent decodes from the same checked bytes, preserving float precision.
    return tuple(
        pd.read_csv(
            BytesIO(payload),
            index_col=0,
            parse_dates=[0],
            converters={k: float for k in ("open", "high", "low", "close", "volume")},
        )
        for _ in range(2)
    )


_inputs = {}


def worker_init(snapshot_paths: dict[str, Path]):
    _inputs.clear()
    for market, path in snapshot_paths.items():
        _inputs[market] = (path.stem, *_read(path))


def worker_bars(market: str) -> pd.DataFrame:
    return _inputs[market][1]


def _compute(card, digest, bars, replay):
    try:
        _check(bars, card)
        _check(replay, card)
        split = len(bars) * 7 // 10
        metrics = _measure(bars, card, split)
        # Compare every trade before applying any trial-dependent statistics.
        if metrics != _measure(replay, card.copy(), split):
            raise ValueError("verifier mismatch")
        return dict(
            card=card,
            start=str(bars.index[0]),
            holdout=str(bars.index[split]),
            end=str(bars.index[-1]),
            sha256=digest,
            **metrics,
        )
    except ValueError as exc:
        return dict(card=card, reason=str(exc))


def compute(card: dict) -> dict:
    """Worker-only operation. No verdict or ledger writes."""
    return _compute(card, *_inputs[card["market"]])


def _key(card):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", card["id"]):
        raise ValueError("unsafe rule id")
    return tuple(card[k] for k in ("market", "strategy", "window", "stop"))


class Writer:
    """Own the ledger under the research lock. Commit in proposal order."""

    def __init__(self, root: Path, planned_trials: int):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.ledger = root / "trials.csv"
        self.planned_trials = planned_trials
        self.ids = set()
        self.seen = set()
        self.passed = 0
        self._history = array("d")
        if self.ledger.exists():
            with self.ledger.open(newline="") as stream:
                for row in csv.DictReader(stream):
                    card = json.loads(row["result"])["card"]
                    self.ids.add(card["id"])
                    self.seen.add(_key(card))
                    self.passed += row["passed"] == "True"
                    self._history.append(float(row["sharpe"]))

    @property
    def count(self):
        return len(self._history)

    def commit(self, computed: dict) -> dict:
        card = computed["card"]
        key = _key(card)
        if key in self.seen:
            raise ValueError("rule already tested")
        if card["id"] in self.ids:
            raise ValueError("rule id already used")
        trials = max(self.count + 1, self.planned_trials)
        result = dict(
            card=card,
            trials=trials,
            fee=FEE,
            slippage=SLIP,
            drawdown=0.0,
            passed=False,
            verified=False,
        )
        if "reason" in computed:
            result["reason"] = computed["reason"]
        else:
            metrics = computed.copy()
            returns = metrics.pop("returns")
            n = len(returns)
            dsr = 0
            if n >= 100:
                # A contiguous buffer avoids copying the ledger into Python lists.
                # Preserve the original np.var reduction and null sampling floor.
                self._history.append(metrics["sharpe"])
                try:
                    variance = max(
                        float(np.var(np.frombuffer(self._history, dtype=float))), 1 / (n - 1)
                    )
                finally:
                    self._history.pop()
                dsr = deflated_sharpe(returns, trials, variance)["dsr"]
            result.update(metrics, verified=True, dsr=dsr)
            checks = {
                "net return <= 0": metrics["net_return"] > 0,
                "under 100 trades": metrics["trades"] >= 100,
                "t-stat <= 3": metrics["t_stat"] > 3,
                "deflated Sharpe <= 0.95": dsr > 0.95,
                "drawdown >= 10%": metrics["drawdown"] < MAX_DRAWDOWN,
            }
            failed = [reason for reason, passed in checks.items() if not passed]
            result.update(passed=not failed, reason=", ".join(failed) or "all gates passed")
        with self.ledger.open("a", newline="") as stream:
            row = dict(
                id=card["id"],
                passed=result["passed"],
                reason=result["reason"],
                sharpe=result.get("sharpe", 0),
                result=json.dumps(result, allow_nan=False),
            )
            writer = csv.DictWriter(stream, fieldnames=list(row))
            if not stream.tell():
                writer.writeheader()
            writer.writerow(row)
        self._history.append(row["sharpe"])
        self.ids.add(card["id"])
        self.seen.add(key)
        self.passed += result["passed"]
        return _publish(self.root, result)


def evaluate(root: Path, card: dict, bars: pd.DataFrame, *, planned_trials: int = 1) -> dict:
    """Serial compatibility path. Reuse frozen verdicts without opening another holdout."""
    key = _key(card)
    writer = Writer(root, planned_trials)
    if key in writer.seen:
        with writer.ledger.open(newline="") as stream:
            for row in csv.DictReader(stream):
                old = json.loads(row["result"])
                if _key(old["card"]) == key:
                    return _publish(root, old)
    if card["id"] in writer.ids:
        raise ValueError("rule id already used")
    try:
        _check(bars, card)
        path = prepare(root, {card["market"]: bars})[card["market"]]
        _, replay = _read(path)
        computed = _compute(card, path.stem, bars, replay)
    except ValueError as exc:
        computed = dict(card=card, reason=str(exc))
    return writer.commit(computed)


@lru_cache(maxsize=2)
def _pass_offsets(ledger: Path):
    # Cache only locations, never permissions. The engine rereads every PASS.
    return dict(file=None, offset=0, passes=[])


def _ledger_line(stream):
    raw = stream.readline()
    if not raw.endswith(b"\n"):
        raise ValueError("incomplete ledger row")
    return next(csv.reader([raw.decode("utf-8")], strict=True))


def approved_records(root: Path) -> list[dict]:
    """Incrementally index an append-only ledger and revalidate all active passes."""
    ledger = (root / "trials.csv").absolute()
    cache = _pass_offsets(ledger)
    try:
        with ledger.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            identity = stat.st_dev, stat.st_ino
            if _ledger_line(stream) != ["id", "passed", "reason", "sharpe", "result"]:
                raise ValueError("unexpected ledger header")
            if cache["file"] != identity or stat.st_size < cache["offset"]:
                cache.update(file=identity, offset=stream.tell(), passes=[])
            stream.seek(cache["offset"])
            while stream.tell() < stat.st_size:
                start = stream.tell()
                name, status, _, _, _ = _ledger_line(stream)
                if status == "True":
                    cache["passes"].append(start)
                elif status != "False":
                    raise ValueError("invalid verdict status")
                cache["offset"] = stream.tell()
            results = []
            for start in cache["passes"]:
                stream.seek(start)
                name, status, _, _, payload = _ledger_line(stream)
                record = json.loads(payload)
                if status != "True" or not isinstance(record, dict):
                    raise ValueError("modified ledger row")
                if (
                    record.get("passed") is not True
                    or record.get("verified") is not True
                    or record["card"]["id"] != name
                    or not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
                ):
                    continue
                try:
                    current = json.loads((root / "verdicts" / f"{name}.json").read_text())
                except (OSError, ValueError):
                    continue
                if current == record:
                    results.append(record)
            return results
    except (OSError, ValueError, TypeError, KeyError, csv.Error, StopIteration):
        # Keep the last complete offset on concurrent append. A replacement or
        # truncation automatically invalidates the cached positions on next read.
        return []


def verified(root: Path, verdict: dict) -> bool:
    """Require the exact machine verdict originally recorded by the verifier."""
    if (
        not isinstance(verdict, dict)
        or verdict.get("passed") is not True
        or verdict.get("verified") is not True
    ):
        return False
    try:
        with (root / "trials.csv").open(newline="") as stream:
            return any(
                row["passed"] == "True" and json.loads(row["result"]) == verdict
                for row in csv.DictReader(stream)
            )
    except (OSError, ValueError, KeyError, csv.Error):
        return False
