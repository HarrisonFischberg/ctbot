"""Low-priority research. Only the parent owns the ledgers."""

import json
import multiprocessing
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from itertools import islice

from . import capacity, discovery, gates, lead, rules, scanner


def _train(key):
    return discovery.score(gates.worker_bars(key[0]), key, "")


def _report(root, writer, results, exhausted):
    rows = []
    lines = [
        f"# Desk jobs · {datetime.now(UTC).isoformat()}",
        "MARKET | STRATEGY | EVIDENCE | NEXT STEP",
        "--- | --- | --- | ---",
    ]
    for result in results:
        card = result["card"]
        status = "PASS → risk" if result["passed"] else "KILL · " + result["reason"]
        lines.append(f"{card['market']} | {card['id']} | verdicts/{card['id']}.md | {status}")
        rows.append(
            dict(
                market=card["market"],
                strategy=card["strategy"],
                window=card["window"],
                trades=result.get("trades", 0),
                **{
                    k: result.get(k)
                    for k in ("passed", "net_return", "drawdown", "t_stat", "dsr", "reason")
                },
            )
        )
    if exhausted:
        lines.append("Watchlist | Discovery | screens.csv | Catalog exhausted, no retests")
    progress = dict(
        updated_at=datetime.now(UTC).isoformat(),
        tested=writer.count,
        passed=writer.passed,
        exhausted=exhausted,
        results=rows,
    )
    lead._save(root / "discovery.json", json.dumps(progress, allow_nan=False))
    lead._save(root / "jobs.md", "\n".join(lines))


def run_parallel(root, markets):
    capacity.lower_priority()
    path = root / "parallel.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    started = datetime.now(UTC)
    clock = time.monotonic()
    completed = 0
    screened = previous.get("screened", 0)

    def publish(status, workers=0):
        elapsed = max(0.001, time.monotonic() - clock)
        payload = dict(
            updated_at=datetime.now(UTC).isoformat(),
            started_at=started.isoformat(),
            workers=workers,
            screened=screened,
            completed=completed,
            per_minute=round(60 * completed / elapsed, 1),
            status=status,
            markets=markets,
        )
        lead._save(path, json.dumps(payload))

    # Cron supervises once a minute. On exhaustion still refresh market notes hourly.
    exhausted = previous.get("status") == "exhausted" and previous.get("markets") == markets
    if exhausted and started.minute != 5:
        return
    slots, reason = capacity.limit(root)
    if not slots:
        publish("paused · " + reason)
        return
    if not exhausted:
        publish("refreshing prices")
    frames, run = scanner.collect(root, markets)
    if not frames:
        publish("paused · no complete market history")
        return
    seen = discovery.attempted(root)
    screened = len(seen)
    # Charge the whole planned search to DSR from the first verdict onward.
    planned = screened + sum(key not in seen for key in rules.candidates(markets))
    writer = gates.Writer(root, planned_trials=planned)
    pending = (key for key in rules.candidates(frames) if key not in seen)
    snapshots = gates.prepare(root, frames)
    results = []
    last_update = 0
    queue = root / "queue"
    queue.mkdir(exist_ok=True)
    while True:
        slots, reason = capacity.limit(root)
        if not slots:
            if results:
                _report(root, writer, results, False)
            publish("paused · " + reason)
            return
        with ProcessPoolExecutor(
            max_workers=slots,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=gates.worker_init,
            initargs=(snapshots,),
        ) as pool:
            while capacity.limit(root)[0] == slots:
                # Keep selection groups of ten stable regardless of worker count.
                keys = list(islice(pending, 10))
                if not keys:
                    done = len(frames) == len(markets)
                    if results:
                        _report(root, writer, results, done)
                    publish("exhausted" if done else "paused · incomplete markets")
                    return
                scores = list(pool.map(_train, keys))
                for score in scores:
                    score["run"] = run
                finalists = discovery.finalists(root, scores)
                screened += len(scores)
                cards = []
                for market, strategy, window in finalists:
                    card = lead.rule_card(
                        dict(
                            market=market,
                            strategy=strategy,
                            window=window,
                            stop=0.02,
                            rationale=rules.FAMILIES[strategy],
                            evidence=f"research/{run}/price.md ({market}, Binance.US 1h)",
                        ),
                        markets,
                    )
                    if not lead.has_evidence(root, card):
                        raise ValueError("Missing market evidence")
                    lead._save(queue / (card["id"] + ".json"), json.dumps(card))
                    cards.append(card)
                # Ordered map fixes which historical Sharpes enter each trial.
                results = [
                    writer.commit(measurement) for measurement in pool.map(gates.compute, cards)
                ]
                completed += len(results)
                if time.monotonic() - last_update >= 5 or any(r["passed"] for r in results):
                    _report(root, writer, results, False)
                    publish("running", slots)
                    last_update = time.monotonic()
