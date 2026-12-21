"""Synchronous paper portfolio driven by public spot candles. No broker credentials."""

import asyncio
import csv
import json
import math
from pathlib import Path

import pandas as pd

from . import risk
from .rules import target


def _log(root, message):
    with (root / "engine.log").open("a") as log:
        print(pd.Timestamp.now("UTC").isoformat(), message, file=log)


def _save(root, state, export=True):
    # Atomic snapshot is authoritative. Rebuild the CSV on restart or a fill.
    path = root / "paper.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, allow_nan=False))
    tmp.replace(path)
    if not export:
        return
    trades = root / "trades.csv"
    with tmp.open("w", newline="") as out:
        writer = csv.DictWriter(
            out, fieldnames="time market id side price size fees slippage reason".split()
        )
        writer.writeheader()
        writer.writerows(state["fills"])
    tmp.replace(trades)


def _load(root, capital):
    path = root / "paper.json"
    if path.exists():
        return json.loads(path.read_text())
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("invalid paper capital")
    return dict(
        capital=capital,
        cash=capital,
        equity=capital,
        peak=capital,
        day_start=capital,
        day_low=capital,
        day=None,
        positions={},
        bar=None,
        fills=[],
    )


def _fill(state, stamp, key, raw, reason, entry=None):
    positions = state["positions"]
    if entry:
        positions[key] = entry
    p = entry or positions.pop(key)
    direction = 1 if entry else -1
    price = raw * (1 + direction * risk.SLIPPAGE)
    fees = price * p["size"] * risk.FEE
    state["cash"] -= direction * price * p["size"] + fees
    state["fills"].append(
        dict(
            time=stamp.isoformat(),
            market=p["market"],
            id=key,
            side="BUY" if entry else "SELL",
            price=price,
            size=p["size"],
            fees=fees,
            slippage=abs(raw - price),
            reason=reason,
        )
    )


def _mark(state):
    value = state["cash"] + sum(p["size"] * p["mark"] for p in state["positions"].values())
    state["equity"] = value
    state["peak"] = max(value, state["peak"])
    state["day_low"] = min(value, state["day_low"])


def _halt(root, state):
    # Also available during reconnect/backoff, using last persisted marks.
    if not risk.killed(root):
        return False
    for key, p in list(state["positions"].items()):
        _fill(state, pd.Timestamp.now("UTC"), key, p["mark"], "kill at last mark")
    _mark(state)
    _save(root, state)
    _log(root, "kill switch, paper account flat")
    return True


def _open(root, state, stamp, bars, opens, verdicts, allow_entries):
    """Use only earlier closed candles to decide the new hour's orders."""
    positions = state["positions"]
    day = stamp.date().isoformat()
    if day != state["day"]:
        state.update(day=day, day_start=state["equity"], day_low=state["equity"])
    state["bar"] = stamp.isoformat()
    wanted = {}
    for v in verdicts:
        c = v["card"]
        if c["market"] in bars:
            signal = target(bars[c["market"]].loc[lambda x: x.index < stamp], c).iloc[-1]
            if pd.notna(signal) and signal:
                wanted[c["id"]] = c
    for key, p in list(positions.items()):
        p["mark"] = opens[p["market"]]
        if key not in wanted:
            _fill(state, stamp, key, p["mark"], "signal off or approval removed")
    _mark(state)
    worst = max((v["drawdown"] for v in verdicts), default=None)
    if worst is None or risk.check_drawdown(root, state["equity"], state["peak"], worst):
        return
    if not allow_entries:
        _log(root, f"{stamp} skipped stale entries")
        return
    for key, c in wanted.items():
        if key in positions:
            continue
        market = c["market"]
        price = opens[market]
        stop = price * (1 + risk.SLIPPAGE) * (1 - c["stop"])
        qty = risk.size(
            root,
            market,
            price=price,
            stop=stop,
            equity=state["equity"],
            cash=state["cash"],
            day_start=state["day_start"],
            peak=state["peak"],
            positions=len(positions),
            drawdown=worst,
            day_low=state["day_low"],
        )
        if qty > 0:
            _fill(
                state,
                stamp,
                key,
                price,
                "approved signal",
                dict(market=market, size=qty, stop=stop, mark=price, drawdown=worst),
            )
            _mark(state)


def _tick(root, state, stamp, rows):
    """Monitor protective stops even while the hour is still forming."""
    positions = state["positions"]
    worst = max((p["drawdown"] for p in positions.values()), default=None)
    for key, p in list(positions.items()):
        row = rows[p["market"]]
        p["mark"] = float(row["close"])
        if row["low"] <= p["stop"]:
            _fill(state, stamp, key, min(float(row["open"]), p["stop"]), "protective stop")
    _mark(state)
    if worst is not None:
        risk.check_drawdown(root, state["equity"], state["peak"], worst)


def _advance(root, state, stamp, rows):
    count = len(state["fills"])
    from .lead import approved
    from .scanner import history

    if state["bar"] != stamp.isoformat():
        previous = pd.Timestamp(state["bar"]) if state["bar"] else stamp
        hours = int((stamp - previous) // pd.Timedelta(hours=1))
        if hours < 0:
            raise ValueError("stale feed")
        bars = {m: history(m, hours=hours + 250) for m in rows}
        expected = pd.date_range(end=stamp, periods=hours + 251, freq="h")[:-1]
        if not all(frame.index[-len(expected) :].equals(expected) for frame in bars.values()):
            raise ValueError("missing or stale hourly history")
        verdicts = approved(root)
        # Recover missed exits but never submit retrospective entries.
        for t in pd.date_range(previous, stamp, freq="h"):
            candle = rows if t == stamp else {m: frame.loc[t] for m, frame in bars.items()}
            if t.isoformat() != state["bar"]:
                opens = {m: float(row["open"]) for m, row in candle.items()}
                _open(
                    root,
                    state,
                    t,
                    bars,
                    opens,
                    verdicts,
                    pd.Timestamp.now("UTC") - t < pd.Timedelta(minutes=1),
                )
            if t != stamp:
                _tick(root, state, t, candle)
        _log(root, f"{stamp} processed, {len(verdicts)} approvals")
    _tick(root, state, pd.Timestamp.now("UTC"), rows)
    _save(root, state, count != len(state["fills"]))


async def _candles(feed, markets, timeout=8):
    """Quiet pairs can go minutes without trades. Refresh the whole batch over REST."""
    pending = asyncio.gather(*(feed.watch_ohlcv(m, "1h") for m in markets))
    try:
        done, _ = await asyncio.wait([pending], timeout=timeout)
        if done:
            return pending.result()
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    return await asyncio.gather(*(feed.fetch_ohlcv(m, "1h", limit=1) for m in markets))


async def _stream(root, state, markets):
    import ccxt.pro as ccxt

    feed = ccxt.binanceus({"options": {"defaultType": "spot", "fetchMarkets": {"types": ["spot"]}}})
    try:
        while not _halt(root, state):
            pending = asyncio.create_task(_candles(feed, markets))
            try:
                async with asyncio.timeout(45):
                    while not pending.done():
                        await asyncio.wait([pending], timeout=1)
                        if _halt(root, state):
                            return
                    batches = pending.result()
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            now = pd.Timestamp.now("UTC")
            stamp = now.floor("h")
            rows = {}
            for m, batch in zip(markets, batches, strict=True):
                ts, o, h, low, c, _ = batch[-1]
                if pd.Timestamp(ts, unit="ms", tz="UTC") != stamp:
                    if now - stamp > pd.Timedelta(seconds=30):
                        raise ValueError("stale candle")
                    break
                if not all(math.isfinite(x) and 0 < low <= x <= h for x in (o, h, low, c)):
                    raise ValueError("invalid candle")
                rows[m] = dict(open=o, low=low, close=c)
            else:
                await asyncio.to_thread(_advance, root, state, stamp, rows)
    finally:
        await feed.close()


async def _watch(root, markets, capital):
    state = _load(root, capital)
    _save(root, state)
    if _halt(root, state):
        return
    if not markets or not set(p["market"] for p in state["positions"].values()).issubset(markets):
        raise ValueError("include every held market in the watchlist")
    delay = 1
    while not _halt(root, state):
        try:
            await _stream(root, state, markets)
            return
        except ImportError:
            raise
        except Exception as exc:
            _log(root, f"{type(exc).__name__} {exc}, reconnect in {delay}s")
            state = _load(root, capital)
            for _ in range(delay):
                if _halt(root, state):
                    return
                await asyncio.sleep(1)
            delay = min(delay * 2, 60)


def run(root: Path, markets: list[str], capital: float):
    """Keep the kill switch responsive independently of the network feed."""
    root.mkdir(parents=True, exist_ok=True)
    asyncio.run(_watch(root, markets, capital))
