"""File-backed coordinator. No broker client, order API or model in the decision path."""

import argparse
import csv
import hashlib
import json
import math
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import discovery, gates, rules, scanner

DEFAULT_MARKETS = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]


def _save(path, text):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    tmp.replace(path)


@contextmanager
def exclusive(root, name):
    import fcntl

    with (root / f".{name}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"Desk {name} already running") from None
        yield


def rule_card(idea, markets):
    """Freeze a numeric rule. Evidence changes must never unlock a second test."""
    evidence = idea.get("evidence", "").strip()
    if not evidence or "NOT VERIFIED" in evidence.upper():
        raise ValueError("return to research for evidence")
    if idea["market"] not in markets or idea.get("timeframe", "1h") != "1h":
        raise ValueError("outside watchlist or timeframe")
    if idea["strategy"] not in ("dip", "breakout") and idea["strategy"] not in rules.FAMILIES:
        raise ValueError("unknown strategy")
    window, stop = idea["window"], idea["stop"]
    if type(window) is not int or not 2 <= window <= 240:
        raise ValueError("invalid window")
    if type(stop) not in (float, int) or not 0 < stop < 1:
        raise ValueError("invalid protective stop")
    key = [idea["market"], idea["strategy"], window, stop]
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
    return dict(idea, id=f"{idea['strategy']}-{digest}", timeframe="1h")


def has_evidence(root, card):
    source = card["evidence"].split()[0]
    if not re.fullmatch(r"research/[0-9TZ]+/price\.md", source):
        return False
    path = root / source
    return path.is_file() and any(
        line.startswith(card["market"] + " ") and "NOT VERIFIED" not in line
        for line in path.read_text().splitlines()
    )


def approved(root: Path) -> list[dict]:
    results = []
    # Open only passes. The archive can contain years of rejected rules.
    ledger = root / "trials.csv"
    if not ledger.exists():
        return []
    with ledger.open(newline="") as stream:
        names = sorted({r["id"] for r in csv.DictReader(stream) if r["passed"] == "True"})
    for name in names:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            continue
        path = root / "verdicts" / f"{name}.json"
        try:
            result = json.loads(path.read_text())
            if result["passed"] is not True:
                continue
            card = result["card"]
            if path.stem != card["id"] or rule_card(card, [card["market"]]) != card:
                continue
            if gates.verified(root, result) and has_evidence(root, card):
                results.append(result)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # A corrupt verdict must not prevent exits or protective stop checks.
            continue
    return results


def hunt(root, markets):
    queue = root / "queue"
    queue.mkdir(exist_ok=True)
    jobs = [
        f"# Desk jobs · {datetime.now(UTC).isoformat()}",
        "MARKET | STRATEGY | EVIDENCE | NEXT STEP",
        "--- | --- | --- | ---",
    ]

    def update(line):
        jobs.append(line)
        _save(root / "jobs.md", "\n".join(jobs))

    update("Watchlist | Scan | AGENTS.md | Research running")
    try:
        frames, ideas = scanner.scan(root, markets)
        jobs.pop()
        update(f"Watchlist | Scan | research/map.md | Lead received {len(ideas)} ideas")
        cards = {}
        for idea in ideas:
            try:
                card = rule_card(idea, markets)
                if not has_evidence(root, card):
                    raise ValueError("missing price note")
                if card["market"] not in frames:
                    raise ValueError("missing bars")
            except (ValueError, KeyError) as exc:
                update(
                    f"{idea.get('market')} | {idea.get('strategy')} | Missing | Research · {exc}"
                )
                continue
            path = queue / f"{card['id']}.json"
            if not path.exists():
                _save(path, json.dumps(card, indent=2, allow_nan=False))
            frozen = json.loads(path.read_text())
            if rule_card(frozen, markets)["id"] != card["id"] or frozen["id"] != card["id"]:
                raise ValueError("queue identity mismatch")
            cards[card["id"]] = frozen

        previous = set()
        if (root / "trials.csv").exists():
            with (root / "trials.csv").open(newline="") as f:
                previous = {row["id"] for row in csv.DictReader(f)}
        count = max(len(previous.union(cards)), len(discovery.attempted(root)))
        results = []
        for name, card in cards.items():
            prefix = f"{card['market']} | {name} | "
            update(prefix + f"queue/{name}.json | Verifier running")
            result = gates.evaluate(root, card, frames[card["market"]], planned_trials=count)
            results.append(
                dict(
                    market=card["market"],
                    strategy=card["strategy"],
                    window=card["window"],
                    **{
                        k: result.get(k)
                        for k in (
                            "passed",
                            "trades",
                            "net_return",
                            "drawdown",
                            "t_stat",
                            "dsr",
                            "reason",
                        )
                    },
                )
            )
            jobs.pop()
            status = "PASS → risk" if result["passed"] else "KILL · " + result["reason"]
            update(prefix + f"verdicts/{name}.md | {status}")
        if not frames:
            raise RuntimeError("No market history available. Check research/map.md")
        exhausted = not ideas and len(frames) == len(markets)
        if exhausted:
            update("Watchlist | Discovery | screens.csv | Catalog exhausted, no retests")
        progress = dict(
            updated_at=datetime.now(UTC).isoformat(),
            tested=len(previous.union(cards)),
            passed=len(approved(root)),
            exhausted=exhausted,
            results=results,
        )
        _save(root / "discovery.json", json.dumps(progress, allow_nan=False))
    except Exception as exc:
        update(f"Watchlist | Hunt | {type(exc).__name__} | Lead · investigate")
        raise


def review(root):
    lines = [f"# Desk review · {datetime.now(UTC).isoformat()}"]
    for flag in ("kill.flag", "drawdown.flag"):
        if (root / flag).exists():
            lines.append(f"- HALTED · {flag} needs operator review")
    state = root / "paper.json"
    if state.exists():
        book = json.loads(state.read_text())
        lines.append(
            f"- Paper equity {book['equity']:,.2f} USDT · P&L {book['equity'] - book['capital']:+,.2f} · {len(book['positions'])} open"
        )
        if book.get("bar"):
            age = datetime.now(UTC) - datetime.fromisoformat(book["bar"])
            if age.total_seconds() > 7500:
                lines.append("- Stale hourly data · inspect engine.log")
        trades = root / "trades.csv"
        rows = []
        if trades.exists():
            with trades.open(newline="") as f:
                rows = list(csv.DictReader(f))
        if len(rows) != len(book["fills"]):
            lines.append("- Fill count mismatch · reconcile trades.csv against paper.json")
    else:
        lines.append("- No paper snapshot yet")
    for filename in ("risk.log", "engine.log"):
        path = root / filename
        if path.exists():
            entries = [
                line
                for line in path.read_text().splitlines()
                if any(
                    tag in line.upper()
                    for tag in ("BLOCK", "ERROR", "DRIFT", "GAP", "MISS", "RECONNECT", "STALE")
                )
            ]
            if entries:
                lines.append(f"\nLatest alerts in {filename}")
                lines.extend(f"- {line}" for line in entries[-10:])
    _save(root / "review.md", "\n".join(lines))
    return lines


def brief(root):
    lines = review(root)
    lines[0] = lines[0].replace("review", "brief")
    passed = [r["card"] for r in approved(root)]
    lines.append("\n## Eligible for paper execution")
    lines.extend([f"- {c['market']} · {c['id']}" for c in passed] or ["- None"])
    jobs = root / "jobs.md"
    if jobs.exists():
        board = jobs.read_text().splitlines()
        killed = sum("| KILL" in line for line in board)
        lines.append(f"\nLatest hunt · {killed} rejected. See jobs.md for individual gates.")
        lines.extend(line for line in board if "investigate" in line or "Missing" in line)
    lines.append("\nLive trading is disabled. Limit changes require operator review.")
    _save(root / "brief.md", "\n".join(lines))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["hunt", "review", "brief", "engine", "kill", "consult"])
    parser.add_argument("--goal", default="Review the latest hourly paper hunt and its risks")
    parser.add_argument("--markets", nargs="+", default=DEFAULT_MARKETS)
    parser.add_argument("--capital", type=float, default=10000)
    parser.add_argument("--reports", type=Path, default=Path("reports"))
    args = parser.parse_args()
    root = args.reports
    root.mkdir(parents=True, exist_ok=True)
    if args.action == "kill":
        (root / "kill.flag").touch()
        print("Halt requested. Check paper.json for closure.")
        return
    if not math.isfinite(args.capital) or args.capital <= 0:
        parser.error("Paper capital must be positive and finite")
    if any(not re.fullmatch("[A-Z0-9]{2,15}/USDT", m) for m in args.markets):
        parser.error("Expected USDT spot pairs such as BTC/USDT")
    markets = list(dict.fromkeys(args.markets))
    with exclusive(root, "engine" if args.action == "engine" else "research"):
        if args.action == "engine":
            from .engine import run

            run(root, markets, args.capital)
        elif args.action == "consult":
            from .agents import consult

            print(consult(root, args.goal))
        elif args.action == "review":
            print("\n".join(review(root)))
        else:
            if args.action == "hunt":
                hunt(root, markets)
            print(brief(root))


if __name__ == "__main__":
    main()
