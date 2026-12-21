"""Fixed discovery order and training-only selection."""

import csv
import json
from itertools import islice

from . import gates, rules


def attempted(root):
    """Include legacy trials. Count each screened rule exactly once."""
    seen = set()
    for name in ("trials.csv", "screens.csv"):
        path = root / name
        if path.exists():
            with path.open(newline="") as stream:
                for row in csv.DictReader(stream):
                    c = json.loads(row["result"])["card"] if name == "trials.csv" else row
                    seen.add((c["market"], c["strategy"], int(c["window"])))
    return seen


def select(root, frames, run):
    seen = attempted(root)
    remaining = (key for key in rules.candidates(list(frames)) if key not in seen)
    scores = [score(frames[key[0]], key, run) for key in islice(remaining, 10)]
    return finalists(root, scores)


def score(bars, key, run):
    market, strategy, window = key
    train = bars.iloc[: len(bars) * 7 // 10]
    card = dict(market=market, strategy=strategy, window=window, stop=0.02)
    signals = rules.target(train, card).to_numpy()
    trades, net, dd = gates._simulate(train, signals, card["stop"], 0, len(train))
    return dict(**card, run=run, trades=len(trades), net=net, drawdown=dd)


def finalists(root, scores):
    # Favor activity consistent with 100 trades over 30% of the sample, then
    # net return less drawdown. Count eliminated trials before opening the holdout.
    scores.sort(key=lambda r: (r["trades"] * 3 >= 700, r["net"] - r["drawdown"]), reverse=True)
    if scores:
        with (root / "screens.csv").open("a", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=[*scores[0], "selected"])
            if not stream.tell():
                writer.writeheader()
            for i, row in enumerate(scores):
                writer.writerow(dict(row, selected=i < 5))
    return [(s["market"], s["strategy"], s["window"]) for s in scores[:5]]
