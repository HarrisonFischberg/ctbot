"""Public data only. Snapshot commentary never selects rules or changes their parameters."""

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import cache
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd

from ctbot.net import HttpSource

_NEWS = "https://www.coindesk.com/arc/outboundfeeds/rss/"
_HOUR = 3_600_000
_MISSING = "NOT VERIFIED"
# Defined before looking at recent bars. Cycle over all market/template pairs.
_RULES = (("breakout", 12), ("dip", 12), ("breakout", 24), ("dip", 24), ("breakout", 48))


@cache
def _client():
    import ccxt

    return ccxt.binanceus()


def history(market: str, hours: int = 2400) -> pd.DataFrame:
    """Return contiguous closed Binance.US spot bars, with UTC opening timestamps."""
    end = pd.Timestamp.now(tz="UTC").floor("h")
    cursor = int(end.timestamp()) * 1000 - hours * _HOUR
    rows = []
    while len(rows) < hours:
        count = min(1000, hours - len(rows))
        batch = _client().fetch_ohlcv(market, "1h", since=cursor, limit=count)
        if len(batch) != count or any(r[0] != cursor + i * _HOUR for i, r in enumerate(batch)):
            raise ValueError(f"{market} has incomplete hourly history")
        rows.extend(batch)
        cursor += count * _HOUR
    bars = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    bars.index = pd.to_datetime(bars.pop("time"), unit="ms", utc=True)
    if (
        not np.isfinite(bars.values).all()
        or (bars.volume < 0).any()
        or (bars.low <= 0).any()
        or (bars.low > bars[["open", "close"]].min(axis=1)).any()
        or (bars.high < bars[["open", "close"]].max(axis=1)).any()
    ):
        raise ValueError("invalid OHLCV")
    return bars


@cache
def _feed():
    return HttpSource("CoinDesk")


def _headlines(now):
    # Treat titles as untrusted quotations. Never pass them to a strategy or executor.
    feed = ET.fromstring(_feed().get_bytes(_NEWS))
    lines = []
    for item in feed.iter("item"):
        try:
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
            title = " ".join(item.findtext("title", "").split())
            if title and now - timedelta(days=1) <= published <= now:
                lines.append(f"> {published.isoformat()} {title[:250]}")
        except (TypeError, ValueError):
            continue
    return "\n".join(lines[:8]) or _MISSING


@cache
def _perp_source():
    return HttpSource("Deribit")


def _instrument(market):
    base = market.split("/")[0]
    return base + ("-PERPETUAL" if base in {"BTC", "ETH"} else "_USDC-PERPETUAL")


def _derivatives(market):
    info = _perp_source().get_json(
        "https://www.deribit.com/api/v2/public/ticker", {"instrument_name": _instrument(market)}
    )["result"]
    rate = float(info["funding_8h"])
    interest = float(info["open_interest"])
    if not math.isfinite(rate) or not math.isfinite(interest) or interest < 0:
        raise ValueError("invalid derivatives data")
    return rate, interest


def _book(market):
    book = _client().fetch_order_book(market, limit=20)
    bid, ask = (sum(row[1] for row in book[key]) for key in ("bids", "asks"))
    if not math.isfinite(bid + ask) or min(bid, ask) <= 0:
        raise ValueError("invalid book")
    return bid, ask, (bid - ask) / (bid + ask)


def _observe(fn, *args):
    try:
        return fn(*args), datetime.now(UTC).isoformat()
    except Exception as exc:
        # Missing data invalidates this observation only. Avoid logging request details.
        return None, f"{datetime.now(UTC).isoformat()} {_MISSING} ({type(exc).__name__})"


def scan(root: Path, markets: list[str]) -> tuple[dict[str, pd.DataFrame], list[dict]]:
    now = datetime.now(UTC)
    run = now.strftime("%Y%m%dT%H%M%S%fZ")
    folder = root / "research" / run
    data = root / "data"
    folder.mkdir(parents=True)
    data.mkdir(exist_ok=True)
    markets = list(dict.fromkeys(markets))
    headlines, stamp = _observe(_headlines, now)
    notes = {
        "news": [f"CoinDesk global headlines, last 24h ({_NEWS}) {stamp}\n\n{headlines or ''}"],
        "price": [],
        "funding": [],
        "book": [],
    }
    summary = [
        f"# Market map {run}",
        "History uses 2,400 contiguous closed hourly bars. Price determines regime. Funding and depth only flag conflicts.",
        "[Price](price.md) · [News](news.md) · [Funding and OI](funding.md) · [Book](book.md)",
    ]
    frames = {}
    for market in markets:
        if not re.fullmatch(r"[A-Z0-9]+/USDT", market):
            raise ValueError("Expected Binance.US spot market such as BTC/USDT")
        bars, stamp = _observe(history, market)
        source = f"{market} Binance.US spot OHLCV 1h {stamp}"
        perp, when = _observe(_derivatives, market)
        funding = f"{market} Deribit {_instrument(market)} {when}"
        if perp:
            rate, oi = perp
            funding += f" 8h funding {rate:.5%}, open interest {oi:g} (raw exchange units)"
            with (data / f"{market.split('/')[0]}-perp.csv").open("a") as fp:
                fp.write(f"{when},{rate},{oi}\n")
        notes["funding"].append(funding)
        book, when = _observe(_book, market)
        depth = f"{market} Binance.US spot top 20 levels {when}"
        if book:
            bid, ask, imbalance = book
            depth += f" bids {bid:g}, asks {ask:g} base units, imbalance {imbalance:+.2%}"
        notes["book"].append(depth)
        if bars is None:
            notes["price"].append(source)
            summary.append(source)
            continue
        frames[market] = bars
        bars.to_csv(data / f"{market.replace('/', '-')}-1h.csv")
        change = bars.close.iloc[-1] / bars.close.iloc[-25] - 1
        vol = bars.close.tail(25).pct_change().std()
        regime = "volatile" if vol >= 0.015 else "trending" if abs(change) >= 0.02 else "ranging"
        notes["price"].append(
            f"{source}, through bar {bars.index[-1]}, 24h {change:+.2%}, "
            f"hourly volatility {vol:.2%}"
        )
        flags = []
        if perp and change * perp[0] > 0:
            flags.append("funding aligned with move, possible crowding")
        if book and change * book[2] < 0:
            flags.append("depth leans against the move")
        summary.append(f"{market} {regime} ({change:+.2%} over 24h). " + ". ".join(flags))

    ideas = []
    # Skip unavailable markets without changing the pre-registered rotation.
    pairs = [(market, rule) for rule in _RULES for market in markets]
    start = int(now.timestamp() // 14400) * 5 % len(pairs) if pairs else 0
    for market, (strategy, window) in pairs[start:] + pairs[:start]:
        if market not in frames:
            continue
        rationale = (
            "Test whether a new high persists after costs."
            if strategy == "breakout"
            else "Test whether short declines revert after costs."
        )
        evidence = f"research/{run}/price.md ({market}, Binance.US 1h)"
        ideas.append(
            dict(
                market=market,
                timeframe="1h",
                strategy=strategy,
                window=window,
                stop=0.02,
                evidence=evidence,
                rationale=rationale,
            )
        )
        summary.append(f"- {market} 1h {strategy} {window}, stop 2%. {rationale} Source {evidence}")
        if len(ideas) == 5:
            break
    notes["map"] = summary
    for name, lines in notes.items():
        (folder / f"{name}.md").write_text("\n\n".join(lines) + "\n")
    (folder.parent / "map.md").write_text(
        f"[Latest scan]({run}/map.md)\n\n" + "\n\n".join(summary).replace("](", f"]({run}/") + "\n"
    )
    return frames, ideas
