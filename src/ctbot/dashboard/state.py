"""Build the dashboard's JSON snapshot from the bot's local files. Read-only.

Trade ideas come from ideas.jsonl (written by the paper loop); their click status is merged
in from the manual order queue and its results.

Reads the paper ledger, risk state, equity history, strategy config and log file. It never
constructs PaperBroker (which can write the ledger) and never includes secrets: API keys
are not read, and the Robinhood account number is reduced to its last 4 digits.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ctbot import backtest_check, manual_queue, market_hours, thoughts, track_record, trade_log, trading_modes
from ctbot.config import Settings, load_universe
from ctbot.models import Quote
from ctbot.paper.simulator import SLIPPAGE_BPS, buying_power, margin_call
from ctbot.research import bars as bar_cache

log = logging.getLogger(__name__)

QuotesFn = Callable[[list[str]], dict[str, Quote]]

MAX_HISTORY_POINTS = 2000
MAX_LOG_LINES = 300
MAX_FILLS = 50
MAX_TRADE_LOG = 50
MAX_THOUGHTS = 6
MAX_IDEAS = 100
HEARTBEAT_GRACE_S = 15
PERF_PATH = Path("data/lab/performance.json")  # ctbot-perf: 3/6/12-month simulated returns


def _ideas(settings: Settings) -> list[dict[str, Any]]:
    ideas = _read_history(settings.ideas_path, MAX_IDEAS)
    orders = manual_queue.read_orders(settings.manual_orders_path)
    results = {r["order_id"]: r for r in manual_queue.read_results(settings.manual_results_path)}
    by_idea: dict[str, dict[str, Any]] = {}
    for o in orders:  # latest click per idea wins
        if o.get("idea_id"):
            r = results.get(o["id"])
            by_idea[o["idea_id"]] = {"order_id": o["id"], "status": r["status"] if r else "queued",
                                     "reasons": r["reasons"] if r else [], "ts": o["ts"]}
    for idea in ideas:
        idea["click"] = by_idea.get(idea["id"])
    return list(reversed(ideas))


def _manual_activity(settings: Settings) -> list[dict[str, Any]]:
    results = {r["order_id"]: r for r in manual_queue.read_results(settings.manual_results_path)}
    out = []
    for o in manual_queue.read_orders(settings.manual_orders_path)[-30:]:
        r = results.get(o["id"])
        out.append({**o, "status": r["status"] if r else "queued", "reasons": r["reasons"] if r else []})
    return list(reversed(out))


C2_FIELDS = ("strategy_id", "name", "monthly_cost", "r3m", "r6m", "r12m", "maxdd_12m", "sharpe_12m",
             "trades_12m", "long_share", "median_hold_days", "last_date", "age_days", "fails")


def _c2(root: Path | None = None) -> dict[str, Any]:
    """Collective2 research files written by ctbot-c2-rank / ctbot-c2-track. No API calls."""
    from ctbot.research import c2_rank

    root = root or c2_rank.C2_DIR
    rankings = sorted(root.glob("ranking_*.json"))
    ranking = _read_json(rankings[-1]) if rankings else {}
    watch = _read_json(root / "watchlist.json").get("strategies", [])
    track = {r["strategy_id"]: r for r in _read_json(root / "track.json").get("rows", [])}
    by_id = {r["strategy_id"]: r for r in ranking.get("candidates", [])}
    rows = []
    for s in watch:
        sid = s["strategy_id"]
        r, t = by_id.get(sid, {}), track.get(sid, {})
        fwd, spy, fee = t.get("forward_return"), t.get("spy_return"), t.get("fee_drag_on_250")
        rows.append({**{k: r.get(k, s.get(k)) for k in C2_FIELDS}, "added": t.get("added"),
                     "as_of": t.get("as_of"), "months": t.get("months"), "forward_return": fwd,
                     "spy_return": spy, "fee_drag_on_250": fee,
                     "edge_after_fees": (fwd - (fee or 0) - spy) if fwd is not None and spy is not None else None})
    return {
        "ranked_at": ranking.get("generated_at"), "counts": ranking.get("counts", {}),
        "medians": ranking.get("medians", {}), "filters": ranking.get("filters", {}),
        "watchlist": rows, "tracked_at": _read_json(root / "track.json").get("updated"),
        "runners_up": [{k: r.get(k) for k in C2_FIELDS} for r in ranking.get("candidates", [])
                       if not r.get("fails") and r["strategy_id"] not in {w["strategy_id"] for w in watch}][:10],
    }


def model_stats(fills: list[dict[str, Any]], marks: dict[str, float]) -> list[dict[str, Any]]:
    """Per-model round trips from tagged fills (track_record.fifo). A buy's tag names its models;
    the sell that closes it is credited to each, its dollars split evenly between them so the
    models still add up to the account. Open lots are marked to market."""
    stats: dict[str, dict[str, Any]] = {}

    def st(m):
        return stats.setdefault(m, {"model": m, "closed": 0, "wins": 0, "pnl": 0.0, "rets": [],
                                    "open": 0, "open_pnl": 0.0, "exits": {}})

    pieces, lots = track_record.fifo(fills)
    for buy, sell, take, closed in pieces:
        bpx, px, names = float(buy["price"]), float(sell["price"]), track_record.models(buy)
        for m in names:
            s = st(m)
            s["pnl"] += take * (px - bpx) / len(names)
            if closed:  # lot fully closed: count one trade
                s["closed"] += 1
                s["wins"] += px > bpx
                s["rets"].append(px / bpx - 1)
                reason = sell.get("tag") or "?"
                s["exits"][reason] = s["exits"].get(reason, 0) + 1
    for sym, q in lots.items():
        for qty, buy in q:
            names = track_record.models(buy)
            for m in names:
                s = st(m)
                s["open"] += 1
                s["open_pnl"] += qty * (marks.get(sym, float(buy["price"])) - float(buy["price"])) / len(names)
    out = []
    for s in stats.values():
        rets = s.pop("rets")
        s["win_rate"] = s["wins"] / s["closed"] if s["closed"] else None
        s["avg_ret"] = sum(rets) / len(rets) if rets else None
        out.append(s)
    return sorted(out, key=lambda s: s["pnl"] + s["open_pnl"], reverse=True)


def fills_with_pnl(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of the fills; each sell gains 'pnl' and 'pnl_pct': what it made or lost against
    the buy price of the shares it closed (track_record.fifo)."""
    matched: dict[int, list[float]] = {}  # id(sell) -> [shares matched, their cost]
    for buy, sell, take, _ in track_record.fifo(fills)[0]:
        m = matched.setdefault(id(sell), [0.0, 0.0])
        m[0] += take
        m[1] += take * float(buy["price"])
    out = []
    for f in sorted(fills, key=lambda f: f["ts"]):
        qty, cost = matched.get(id(f), (0.0, 0.0))
        f = dict(f)
        if qty > 1e-9:
            px = float(f["price"])
            f["pnl"] = qty * px - cost
            f["pnl_pct"] = px / (cost / qty) - 1
        out.append(f)
    return out


def _desk_file(path: Path, limit: int, *, tail: bool = False) -> tuple[str, float] | None:
    """Return content and timestamp from the same file across atomic desk updates."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            if tail:
                stream.seek(max(0, stat.st_size - limit))
            return stream.read(limit).decode("utf-8", errors="replace"), stat.st_mtime
    except OSError:
        return None


def _desk_book(text: str, modified: float) -> dict[str, Any]:
    """Expose only paper totals, open positions and the last ten simulated fills."""
    def number(value):
        if type(value) not in (float, int) or not math.isfinite(value):
            raise ValueError("Invalid desk number")
        return value

    def label(value):
        if not isinstance(value, str):
            raise ValueError("Invalid desk label")
        return value[:100]

    try:
        book = json.loads(text)
        result = {k: number(book[k]) for k in ("equity", "capital", "cash", "peak", "day_start")}
        result["bar"] = label(book["bar"]) if book["bar"] else None
        result["positions"] = [
            dict(id=label(key), market=label(row["market"]),
                 **{k: number(row[k]) for k in ("size", "mark", "stop")})
            for key, row in book["positions"].items()
        ][:3]
        result["fills"] = [
            {**{k: label(row[k]) for k in ("time", "market", "side", "reason")},
             **{k: number(row[k]) for k in ("price", "size", "fees")}}
            for row in reversed(book["fills"][-10:])
        ]
        result["age_s"] = max(0, int(datetime.now(timezone.utc).timestamp() - modified))
        return result
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
        return {}


def _desk_alerts(reports: Path) -> list[str]:
    alerts = []
    for name in ("risk.log", "engine.log"):
        data = _desk_file(reports / name, 16384, tail=True)
        if not data:
            continue
        for line in data[0].splitlines():
            stamp, _, message = line.partition(" ")
            if not re.fullmatch(r"[0-9T:.+-]+", stamp):
                continue
            if name == "risk.log" and message.startswith("BLOCK "):
                alerts.append(line[:180])
            elif name == "engine.log":
                # Exception strings may contain request details. Never forward them.
                if "reconnect in " in message:
                    alerts.append(f"{stamp} Feed error · reconnecting")
                elif "skipped stale entries" in message:
                    alerts.append(f"{stamp} Skipped stale entries")
    return sorted(alerts, reverse=True)[:10]


def _desk_discovery(text: str) -> dict[str, Any]:
    """Only publish the latest bounded batch and aggregate counts."""
    try:
        batch = json.loads(text)
        stamp = datetime.fromisoformat(batch["updated_at"])
        tested, passed = batch["tested"], batch["passed"]
        if (type(tested) is not int or type(passed) is not int or not 0 <= passed <= tested
                or type(batch["exhausted"]) is not bool or not isinstance(batch["results"], list)):
            return {}
        rows = []
        for row in batch["results"][:50]:
            if (type(row["passed"]) is not bool
                    or any(type(row[k]) is not int or row[k] < 0 for k in ("trades", "window"))
                    or any(not isinstance(row[k], str) for k in ("market", "strategy", "reason"))):
                return {}
            values = {k: row.get(k) for k in ("net_return", "drawdown", "t_stat", "dsr")}
            if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v))
                   for v in values.values()):
                return {}
            rows.append(dict(market=row["market"][:30], strategy=row["strategy"][:100],
                             reason=row["reason"][:250], passed=row["passed"],
                             trades=row["trades"], window=row["window"], **values))
        return {"discovery": dict(updated_at=stamp.isoformat(), tested=tested, passed=passed,
                                  exhausted=batch["exhausted"], results=rows)}
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return {}


def _desk_parallel(text: str) -> dict[str, Any]:
    """Publish worker telemetry only, keeping internal fields out of the dashboard."""
    try:
        row = json.loads(text)
        stamps = {k: datetime.fromisoformat(row[k]) for k in ("started_at", "updated_at")}
        if any(t.tzinfo is None for t in stamps.values()):
            return {}
        counts = {k: row[k] for k in ("workers", "screened", "completed")}
        if any(type(n) is not int or n < 0 for n in counts.values()):
            return {}
        rate, status = row["per_minute"], row["status"]
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0:
            return {}
        if not isinstance(status, str) or not status.strip():
            return {}
        return {"parallel": {
            **{key: stamp.isoformat() for key, stamp in stamps.items()},
            **counts, "per_minute": rate, "status": status.strip()[:100],
        }}
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return {}


def _desk_reports() -> dict[str, Any]:
    reports = Path("reports")
    result: dict[str, Any] = {}
    if reports.is_symlink() or not reports.is_dir():
        return result
    for key in ("brief", "jobs"):
        data = _desk_file(reports / f"{key}.md", 32769)
        if data:
            content = data[0]
            result[key] = content[:32768] + ("… [truncated]" if len(content) > 32768 else "")
    parallel = _desk_file(reports / "parallel.json", 4096)
    if parallel:
        result.update(_desk_parallel(parallel[0]))
    discovery = _desk_file(reports / "discovery.json", 65536)
    if discovery:
        result.update(_desk_discovery(discovery[0]))
    snapshot = _desk_file(reports / "paper.json", 4 * 1024 * 1024)
    if snapshot:
        result.update(_desk_book(*snapshot))
    research = reports / "research"
    if not research.is_symlink():
        scan = _desk_file(research / "map.md", 32768)
        if scan:
            result["scan_at"] = datetime.fromtimestamp(scan[1], timezone.utc).isoformat()
            result["markets"] = [
                line[:200] for line in scan[0].splitlines()
                if re.match(r"^[A-Z0-9]+/USDT (trending|ranging|volatile)\b", line)
            ][:30]
    # A dangling flag symlink also stops the engine. Never read its target.
    halted = [name for name in ("kill.flag", "drawdown.flag")
              if os.path.lexists(reports / name)]
    alerts = _desk_alerts(reports)
    if "age_s" in result or halted or alerts:
        result.update(halted=halted, alerts=alerts)
    return result


def _research() -> dict[str, Any]:
    """Lab leaderboard, trend sweep and tearsheet list (files written by ctbot-lab/-sweep/-tearsheet)."""
    lab = _read_json(Path("data/lab/leaderboard.json"))
    sweep = _read_json(Path("data/lab/sweep_trend.json"))
    reports = sorted(p.name for p in Path("data/reports").glob("*.html")) if Path("data/reports").exists() else []
    return {"lab": {k: lab.get(k) for k in ("generated_at", "cash_apy", "periods", "rows", "walk_forward", "stress")}
            if lab else {},
            "sweep": {k: sweep.get(k) for k in ("symbol", "chosen_in_sample", "oos_sharpe_median",
                                                "oos_sharpe_of_chosen", "rows")} if sweep else {},
            "reports": reports}


def _bot_status(settings: Settings, now: datetime) -> dict[str, Any]:
    hb = _read_json(settings.heartbeat_path)
    if not hb.get("ts"):
        return {"running": False, "age_s": None, "asleep_until": None}
    age = (now - datetime.fromisoformat(hb["ts"])).total_seconds()
    return {"running": age <= HEARTBEAT_GRACE_S, "age_s": age, "asleep_until": hb.get("asleep_until")}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _read_history(path: Path, n: int = MAX_HISTORY_POINTS) -> list[dict[str, Any]]:
    """The last n JSON lines of a file that only grows (bad lines skipped)."""
    out = []
    for line in _tail(path, n):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _tail(path: Path, n: int) -> list[str]:
    """The last n lines, read back from the end: a file months long costs what a short one does."""
    try:
        with path.open("rb") as fh:
            pos = fh.seek(0, os.SEEK_END)
            data = b""
            while pos > 0 and data.count(b"\n") <= n:
                step = min(pos, 1 << 16)
                pos -= step
                fh.seek(pos)
                data = fh.read(step) + data
    except FileNotFoundError:
        return []
    return data.decode(errors="replace").splitlines()[-n:]


def _parse_log(lines: list[str]) -> list[dict[str, str]]:
    """'<date> <time>,ms LEVEL logger message' -> dicts; continuation lines join the previous."""
    out: list[dict[str, str]] = []
    for ln in lines:
        parts = ln.split(" ", 4)
        if len(parts) == 5 and parts[2] in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            msg = parts[4]
            kind = (
                "fill" if msg.startswith("submitted") and "fill=None" not in msg
                else "reject" if msg.startswith(("rejected", "skipping entry"))
                else "risk" if "triggered" in msg or "blocked" in msg
                else "info"
            )
            out.append({"ts": f"{parts[0]} {parts[1]}", "level": parts[2], "logger": parts[3],
                        "msg": msg, "kind": kind})
        elif out:
            out[-1]["msg"] += "\n" + ln
    return out


def _describe(name: str, cls_name: str | None = None) -> str:
    """First paragraph of the model class docstring (what it does, its backtest note)."""
    try:
        from ctbot.strategies.registry import STRATEGY_CLASSES

        cls = STRATEGY_CLASSES[cls_name or name]
        doc = (cls.__doc__ or "").strip() or (__import__(cls.__module__, fromlist=["x"]).__doc__ or "").strip()
        return " ".join(doc.split("\n\n")[0].split())
    except Exception:  # noqa: BLE001
        return ""


def _strategies(path: Path) -> list[dict[str, Any]]:
    import tomllib

    from ctbot.dashboard.plain import describe

    perf = _read_json(PERF_PATH).get("strategies", {})

    from ctbot.strategies.registry import with_library

    try:
        cfg = with_library(tomllib.loads(path.read_text()))
    except (FileNotFoundError, tomllib.TOMLDecodeError):
        return []
    return [
        {
            "name": name,
            "enabled": bool(t.get("enabled", False)),
            "weight": t.get("weight", 1.0),
            "standalone": bool(t.get("standalone", False)),
            "risk": t.get("risk", {}),
            "params": t.get("params", {}),
            "mode": t.get("mode", "trade"),
            "description": _describe(name, t.get("class")),
            "plain": describe(name, t.get("class"), t.get("params", {})),
            "performance": perf.get(name),
        }
        for name, t in cfg.items()
    ]


def _variants(settings: Settings) -> list[dict[str, Any]]:
    """The side-by-side paper books (config/variants.toml) next to the main one."""
    from ctbot import variants

    try:
        return variants.summary(settings)
    except Exception:  # noqa: BLE001 - a results table must never break the page
        log.exception("variants summary failed")
        return []


def _promotions(settings: Settings) -> list[dict[str, Any]]:
    """Learning-loop changes for main: the one waiting for a yes, the active ones, and the last few ended."""
    from ctbot import promote

    items = promote.load(settings)
    return [x for x in items if x["status"] in ("proposed", "active")] + \
        [x for x in items if x["status"] not in ("proposed", "active")][-5:]


def _autopilot(settings: Settings, strategies: list[dict[str, Any]], fills: list[dict[str, Any]],
               now: datetime) -> dict[str, Any]:
    """Autopilot page: the two knobs, and which models it lets trade now and why."""
    from ctbot import autopilot

    cfg = autopilot.load(settings.autopilot_path)
    enabled = [s for s in strategies if s["enabled"]]
    from ctbot import promote

    verdicts = autopilot.decide([s["name"] for s in enabled], fills, now, benched=promote.active(settings)["bench"])
    models = [{"name": s["name"], "plain": s.get("plain"), "description": s.get("description"),
               "systematic": s["name"].startswith("trend_core"), "configured_mode": s["mode"],
               **verdicts[s["name"]]} for s in enabled]
    return {"enabled": cfg.enabled, "max_loss_pct": cfg.max_loss_pct, "giveback_pct": cfg.giveback_pct,
            "min_confidence": cfg.min_confidence, "max_drawdown_pct": cfg.max_drawdown_pct,
            "limits": autopilot.LIMITS, "models": models}


def _trading_modes(settings: Settings, fills: list[dict[str, Any]], day_pnl: float, today) -> dict[str, Any]:
    """Trading tab modes, their change log, and today's P&L after costs (aggressive mode)."""
    cfg = trading_modes.load(settings.trading_modes_path)
    todays = [f for f in fills if market_hours.trading_date(datetime.fromisoformat(f["ts"])) == today]
    commissions = len(todays) * cfg.commission_per_order
    # slippage is already in the fill prices (and the spread, as buys fill at the ask, sells at the bid)
    slippage = sum(f["quantity"] * f["price"] for f in todays) * SLIPPAGE_BPS / 10_000
    return {**asdict(cfg), "log": trading_modes.changes(settings.trading_modes_path),
            "costs": {"fills": len(todays), "commissions": round(commissions, 2), "slippage": round(slippage, 2),
                      "net_day_pnl": round(day_pnl - commissions, 2)}}


def _launcher(settings: Settings, positions: list[dict[str, Any]]) -> dict[str, Any]:
    """Paper launcher runs (ctbot.allocations) with what each one holds now."""
    from ctbot import allocations

    runs = []
    for name, r in allocations.load(settings.allocations_path).items():
        held = [p for p in positions if p.get("model") == name]
        open_pnl = sum(p["pnl"] for p in held)
        gain = float(r.get("realized", 0.0)) + open_pnl
        cost = sum(p["quantity"] * p["avg_cost"] for p in held)
        # cash promised to a running strategy but not spent yet (the bot sizes off cost, as here)
        waiting = max(0.0, float(r["capital"]) - cost) if r.get("status") == allocations.RUNNING else 0.0
        runs.append({"strategy": name, **r, "positions": len(held), "value": sum(p["market_value"] for p in held),
                     "cost": cost, "waiting": waiting,
                     "pnl": open_pnl, "gain": gain, "gain_pct": gain / float(r["capital"]) if r.get("capital") else 0.0})
    allocated = sum(float(r["capital"]) for r in runs if r.get("status") == allocations.RUNNING)
    # cash held for running strategies: not free for a new investment
    reserved = sum(r["waiting"] for r in runs)
    return {"runs": runs, "allocated": allocated, "reserved": reserved, "max_total": settings.risk.max_trading_capital,
            "auto": _read_json(settings.allocations_path.with_name("auto_invest.json")) or None}


_PREV_CLOSE: dict[tuple[str, Any], float | None] = {}  # (symbol, day, file mtime) -> close, so polls skip the CSV


def prev_closes(symbols: list[str], now: datetime, root: Path = bar_cache.CACHE_DIR) -> dict[str, float]:
    """symbol -> close of the trading day before the current (or last) session, from the saved daily
    bars. Left out when the cache doesn't have that exact day, so the page shows a dash, not a wrong change."""
    session = market_hours.trading_date(now if market_hours.session_open(now) else market_hours.last_close(now))
    prev = session - timedelta(days=1)
    while not market_hours.is_trading_day(prev):
        prev -= timedelta(days=1)
    out = {}
    for s in symbols:
        f = bar_cache.cache_path("day", s, root)
        key = (s, prev, f.stat().st_mtime_ns if f.exists() else None)
        if key not in _PREV_CLOSE:  # a daily bar's UTC date is its trading date (Robinhood stamps midnight UTC)
            _PREV_CLOSE[key] = next((b.close for b in reversed(bar_cache.load("day", s, root))
                                     if b.ts.astimezone(timezone.utc).date() == prev), None)
        if _PREV_CLOSE[key]:
            out[s] = _PREV_CLOSE[key]
    return out


def build_state(
    settings: Settings,
    quotes_fn: QuotesFn | None = None,
    now: datetime | None = None,
    data_error: str | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    ledger = _read_json(settings.paper_ledger_path)
    risk_state = _read_json(settings.paper_risk_state_path)
    universe = load_universe(settings.universe_file) if settings.universe_file.exists() else []

    positions = ledger.get("positions", [])
    symbols = sorted({p["symbol"] for p in positions} | set(universe))
    quotes: dict[str, Quote] = {}
    if quotes_fn and symbols:
        try:
            quotes = quotes_fn(symbols)
        except Exception as e:  # noqa: BLE001 - shown in the UI, never fatal
            data_error = data_error or f"{type(e).__name__}: {e}"
    if risk_state.get("no_quote") and market_hours.session_open(now):  # the bot's last stop check had no price
        stale = f"the bot has no fresh price for {', '.join(risk_state['no_quote'])}, so its stop isn't being checked"
        data_error = f"{data_error}; {stale}" if data_error else stale

    cash = float(ledger.get("cash", settings.starting_capital))
    unsettled = sum(float(u["amount"]) for u in ledger.get("unsettled", []))
    brackets = risk_state.get("brackets", {})
    pos_out, market_value = [], 0.0
    prev = prev_closes([p["symbol"] for p in positions], now)
    session = market_hours.trading_date(now if market_hours.session_open(now) else market_hours.last_close(now))
    for p in positions:
        q = quotes.get(p["symbol"])
        last = q.mid if q else None
        px = last if last else p["avg_cost"]
        mv = p["quantity"] * px
        market_value += mv
        b = brackets.get(p["symbol"], {})
        # bought this session: today's change runs from what you paid. shortcut: a same-day add-on to an
        # older position still counts from yesterday's close; per-lot baselines if that ever matters.
        opened = p.get("opened_at") and market_hours.trading_date(datetime.fromisoformat(p["opened_at"])) == session
        base = p["avg_cost"] if opened else prev.get(p["symbol"])
        pos_out.append({
            "symbol": p["symbol"], "quantity": p["quantity"], "avg_cost": p["avg_cost"],
            "last": last, "market_value": mv, "pnl": mv - p["quantity"] * p["avg_cost"],
            "pnl_pct": (px / p["avg_cost"] - 1) if p["avg_cost"] else 0.0,
            "day_change": p["quantity"] * (last - base) if last and base else None,
            "day_change_pct": (last / base - 1) if last and base else None,
            "stop": b.get("stop"), "target": b.get("target"), "opened_at": p.get("opened_at"),
            "trail": b.get("trail"), "peak": b.get("peak"),
            "model": b.get("model"), "exit_at": b.get("exit_at"), "swings": b.get("swings", 0),
        })

    equity = cash + unsettled + market_value
    L = settings.risk
    peak = max(float(risk_state.get("peak_equity", settings.starting_capital)), equity)
    day_start = float(risk_state.get("day_start_equity", equity))
    today = market_hours.trading_date(now)
    day_trades = [d for d in risk_state.get("day_trade_dates", [])
                  if (today - datetime.fromisoformat(d).date()).days < 7]
    acct = settings.robinhood_account_number
    vs_backtest = backtest_check.by_model(
        ledger.get("fills", []), backtest_check.load(settings.strategies_file.with_name("backtests.toml")))
    mults = {m: v["mult"] for m, v in track_record.size_multipliers(
        ledger.get("fills", []), now, L.track_record_prior_trades, L.track_record_min_mult,
        L.track_record_max_mult).items()} if L.track_record_sizing else {}

    return {
        "generated_at": now.isoformat(),
        "mode": settings.mode.value,
        "live_trading_enabled": settings.live_trading_enabled,
        "account": {
            "nickname": settings.robinhood_account_nickname or "not set",
            "last4": acct[-4:] if acct else None,
        },
        "market": {
            "open": market_hours.session_open(now),
            "minutes_to_close": market_hours.minutes_to_close(now),
            "next_open": market_hours.next_open(now).strftime("%a %b %d · %H:%M ET"),
            # closed: the dashboard shows saved prices (dashboard/last_quotes.py); say how old
            "prices_as_of": max(q.ts for q in quotes.values()).astimezone(market_hours.ET).strftime(
                "%a %b %d · %H:%M ET") if quotes and not market_hours.session_open(now) else None,
            "et_time": now.astimezone(market_hours.ET).strftime("%a %b %d · %H:%M:%S ET"),
            "data_source": settings.market_data,
            "data_error": data_error,
        },
        "claude": {"model": settings.claude_model, "effort": settings.claude_effort,
                   "reviews_today": sum(1 for r in _read_history(settings.llm_usage_path)
                                        if r.get("purpose") == "review"
                                        and r.get("day") == market_hours.trading_date(now).isoformat()),
                   "review_budget": settings.max_claude_reviews_per_day},
        "entry_mode": settings.entry_mode,
        "preflight": _read_json(settings.paper_ledger_path.with_name("preflight.json")),
        "bot": _bot_status(settings, now),
        "halted": settings.halt_path.exists(),  # Pause all: no new buys while the HALT file exists; exits still run
        "ideas": _ideas(settings),
        "autopilot": _autopilot(settings, _strategies(settings.strategies_file), ledger.get("fills", []), now),
        "trading_modes": _trading_modes(settings, ledger.get("fills", []), equity - day_start, today),
        "variants": _variants(settings),
        "promotions": _promotions(settings),
        "manual_orders": _manual_activity(settings),
        "collective2": _c2(),
        "research": _research(),
        "desk": _desk_reports(),
        "idea_scores": {k: v for k, v in _read_json(settings.ideas_path.with_name("idea_scores.json")).items()
                        if k in ("generated_at", "scored", "pending", "summary")},
        "models": [
            {**m, "losing_streak": risk_state.get("model_losing_streak", {}).get(m["model"], 0),
             "paused": 0 < L.model_max_losing_streak <= risk_state.get("model_losing_streak", {}).get(m["model"], 0),
             "size_mult": track_record.for_candidate(mults, m["model"].split(",")),
             "backtest": vs_backtest.get(m["model"])}
            for m in model_stats(ledger.get("fills", []), {p["symbol"]: p["last"] for p in pos_out if p["last"]})
        ],
        "account_summary": {
            "starting_capital": settings.starting_capital + float(ledger.get("deposits", 0.0)),
            "equity": equity,
            "cash": cash,
            "unsettled": unsettled,
            "market_value": market_value,
            "total_pnl": equity - settings.starting_capital - float(ledger.get("deposits", 0.0)),
            "peak_equity": peak,
            "drawdown_pct": (equity / peak - 1) if peak else 0.0,
            "day_start_equity": day_start,
            "day_pnl": equity - day_start,
            "day_pnl_pct": (equity / day_start - 1) if day_start else 0.0,
            "kill_switch": bool(risk_state.get("kill_switch", False)),
            "below_floor": bool(risk_state.get("below_floor", False)),
            "day_trades_5d": len(day_trades),
            "deployed": max(0.0, equity - cash),
            "buying_power": buying_power(cash, equity, market_value, settings.paper_margin),
            "borrowed": max(0.0, -cash),
            "margin_call": settings.paper_margin > 1.0 and margin_call(equity, market_value),
            "pulled_back": risk_state.get("risk_off", []),
        },
        "limits": {
            "max_position_pct": L.max_position_pct,
            "max_open_positions": L.max_open_positions,
            "max_daily_loss_pct": L.max_daily_loss_pct,
            "max_total_drawdown_pct": L.max_total_drawdown_pct,
            "pdt_rule": L.pdt_rule,
            "paper_margin": settings.paper_margin,
            "max_day_trades_5d": L.max_day_trades_5d,
            "max_trading_capital": L.max_trading_capital,
            "max_spread_pct": L.max_spread_pct,
            "default_stop_loss_pct": L.default_stop_loss_pct,
            "max_stop_loss_pct": L.max_stop_loss_pct,
            "min_claude_confidence": L.min_claude_confidence,
            "min_share_price": L.min_share_price,
            "min_avg_dollar_volume": L.min_avg_dollar_volume,
            "no_entries_last_minutes": L.no_entries_last_minutes,
            "swing_min_profit_pct": L.swing_min_profit_pct,
            "swing_max_days": L.swing_max_days,
            "model_max_losing_streak": L.model_max_losing_streak,
            "track_record_sizing": L.track_record_sizing,
            "track_record_min_mult": L.track_record_min_mult,
            "track_record_max_mult": L.track_record_max_mult,
            "risk_off_day_loss_pct": L.risk_off_day_loss_pct,
            "risk_off_drawdown_pct": L.risk_off_drawdown_pct,
            "risk_off_trend_symbol": L.risk_off_trend_symbol,
            "risk_off_trend_days": L.risk_off_trend_days,
            "max_sector_pct": L.max_sector_pct,
        },
        "trade_log": trade_log.read(settings.trade_log_path, MAX_TRADE_LOG),
        "thoughts": [{k: t.get(k) for k in ("ts", "kind", "text", "symbol", "models")}
                     for t in thoughts.read(settings.thoughts_path, MAX_THOUGHTS)],
        "positions": pos_out,
        "fills": list(reversed(fills_with_pnl(ledger.get("fills", []))))[:MAX_FILLS],
        "equity_history": _read_history(settings.equity_history_path),
        "watchlist": [
            {"symbol": s, "bid": quotes[s].bid, "ask": quotes[s].ask, "last": quotes[s].last,
             "spread_pct": ((quotes[s].ask - quotes[s].bid) / quotes[s].mid) if quotes[s].mid else None}
            if s in quotes else {"symbol": s}
            for s in universe
        ],
        "strategies": _strategies(settings.strategies_file),
        "launcher": _launcher(settings, pos_out),
        "benchmarks": _read_json(PERF_PATH).get("benchmarks", {}),
        "log": _parse_log(_tail(settings.paper_log_path, MAX_LOG_LINES)),
    }
