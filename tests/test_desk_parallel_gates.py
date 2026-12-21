from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing

import numpy as np
import pandas as pd
import pytest

from ctbot.desk import gates


def inputs():
    close = np.tile([100.0, 100.0, 96.0, 100.0, 100.0, 95.0], 300)
    opening = np.roll(close, 1)
    bars = pd.DataFrame(
        dict(
            open=opening,
            high=np.maximum(close, opening),
            low=np.minimum(close, opening),
            close=close,
            volume=1,
        ),
        index=pd.date_range("2022-01-01", periods=len(close), freq="h", tz="UTC"),
    )
    cards = [
        dict(
            id=f"trial-{n}",
            market="BTC/USDT",
            strategy="dip",
            window=n,
            stop=0.02,
            evidence="research/price.md",
        )
        for n in (2, 3, 4)
    ]
    return bars, cards


def test_parallel_writes_match_serial_including_restart(tmp_path):
    bars, cards = inputs()
    paths = gates.prepare(tmp_path, {"BTC/USDT": bars})
    with ProcessPoolExecutor(
        max_workers=2,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=gates.worker_init,
        initargs=(paths,),
    ) as pool:
        computed = list(pool.map(gates.compute, cards))
    assert not (tmp_path / "trials.csv").exists()
    writer = gates.Writer(tmp_path, 14)
    for i, (card, data) in enumerate(zip(cards, computed)):
        expected = gates.evaluate(tmp_path / "serial", card, bars, planned_trials=14)
        if i == 1:
            writer = gates.Writer(tmp_path, 14)
        assert writer.commit(data) == expected
        assert writer.count == i + 1
        assert writer.passed == len(gates.approved_records(tmp_path))
        with pytest.raises(ValueError, match="already tested"):
            writer.commit(data)
    assert writer.passed >= 1


def test_invalid_snapshot_and_pass_revocation(tmp_path):
    bars, cards = inputs()
    paths = gates.prepare(tmp_path, {"BTC/USDT": bars})
    gates.worker_init(paths)
    assert len(gates.worker_bars("BTC/USDT")) == len(bars)
    result = gates.Writer(tmp_path, 12).commit(gates.compute(cards[0]))
    assert gates.approved_records(tmp_path) == [result]
    path = tmp_path / "verdicts/trial-2.json"
    path.write_text(json.dumps(dict(result, drawdown=0.09)))
    assert not gates.approved_records(tmp_path)
    path.write_text(json.dumps(result))
    ledger = tmp_path / "trials.csv"
    saved = ledger.read_bytes()
    with ledger.open("ab") as stream:
        stream.write(b"partial,True")
    assert not gates.approved_records(tmp_path)
    ledger.write_bytes(saved)
    assert gates.approved_records(tmp_path) == [result]
    ledger.write_bytes(saved.splitlines(keepends=True)[0])
    assert not gates.approved_records(tmp_path)
    paths["BTC/USDT"].write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="snapshot mismatch"):
        gates.worker_init(paths)
