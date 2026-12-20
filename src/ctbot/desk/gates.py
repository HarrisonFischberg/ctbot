"""Single-use chronological trials for fixed, long-only hourly paper rules."""

import csv
import hashlib
import json
import math
import re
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


def _measure(bars, card, split, history, trials):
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
    # Per-trade units throughout. Floor the dispersion at the null sampling
    # variance when the trial archive is short or contains similar strategies.
    variance = max(float(np.var([*history, sr])), 1 / max(n - 1, 1))
    dsr = deflated_sharpe(returns, trials, variance)["dsr"] if n >= 100 else 0
    return dict(
        training_return=training,
        net_return=net,
        drawdown=dd,
        trades=n,
        sharpe=sr,
        t_stat=sr * math.sqrt(n),
        dsr=dsr,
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


def evaluate(root: Path, card: dict, bars: pd.DataFrame, *, planned_trials: int = 1) -> dict:
    """Call serially. Count planned batch trials too, including rules tested later."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", card["id"]):
        raise ValueError("unsafe rule id")
    root.mkdir(parents=True, exist_ok=True)
    ledger = root / "trials.csv"
    previous = []
    if ledger.exists():
        with ledger.open(newline="") as stream:
            previous = list(csv.DictReader(stream))
    key = [card[k] for k in ("market", "strategy", "window", "stop")]
    for row in previous:
        old = json.loads(row["result"])
        if key == [old["card"][k] for k in ("market", "strategy", "window", "stop")]:
            return _publish(root, old)
        if old["card"]["id"] == card["id"]:
            raise ValueError("rule id already used")
    trials = max(len(previous) + 1, planned_trials)
    result = dict(
        card=card, trials=trials, fee=FEE, slippage=SLIP, drawdown=0.0, passed=False, verified=False
    )
    try:
        _check(bars, card)
        split = len(bars) * 7 // 10
        payload = bars.to_csv().encode()
        digest = hashlib.sha256(payload).hexdigest()
        snapshot = root / "snapshots" / f"{digest}.csv"
        snapshot.parent.mkdir(exist_ok=True)
        if not snapshot.exists():
            snapshot.write_bytes(payload)
        result.update(
            start=str(bars.index[0]),
            holdout=str(bars.index[split]),
            end=str(bars.index[-1]),
            sha256=digest,
        )
        history = [float(r["sharpe"]) for r in previous]
        metrics = _measure(bars, card, split, history, trials)
        if hashlib.sha256(snapshot.read_bytes()).hexdigest() != digest:
            raise ValueError("snapshot mismatch")
        replay = pd.read_csv(
            snapshot, index_col=0, parse_dates=[0], converters={col: float for col in bars.columns}
        )
        _check(replay, card)
        if metrics != _measure(replay, card.copy(), split, history, trials):
            raise ValueError("verifier mismatch")
        result.update(metrics, verified=True)
        checks = {
            "net return <= 0": metrics["net_return"] > 0,
            "under 100 trades": metrics["trades"] >= 100,
            "t-stat <= 3": metrics["t_stat"] > 3,
            "deflated Sharpe <= 0.95": metrics["dsr"] > 0.95,
            "drawdown >= 10%": metrics["drawdown"] < MAX_DRAWDOWN,
        }
        failed = [reason for reason, passed in checks.items() if not passed]
        result.update(passed=not failed, reason=", ".join(failed) or "all gates passed")
    except ValueError as exc:
        result["reason"] = str(exc)
    with ledger.open("a", newline="") as stream:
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
    return _publish(root, result)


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
