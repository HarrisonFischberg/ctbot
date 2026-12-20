import math

import pytest

from ctbot.desk.risk import check_drawdown, killed, size


def order(root, **changes):
    account = dict(
        price=100,
        stop=95,
        equity=10000,
        cash=10000,
        day_start=10000,
        day_low=10000,
        peak=10000,
        positions=0,
        drawdown=0.04,
    )
    return size(root, "BTC/USDT", **(account | changes))


def test_size_covers_both_legs_and_cash(tmp_path):
    cost = 100 * 1.001 * 1.001
    loss = cost - 95 * 0.999 * 0.999
    qty = order(tmp_path)
    assert qty * loss == pytest.approx(50)
    assert 0 < order(tmp_path, stop=90) < qty
    assert 0 < order(tmp_path, cash=20) * cost <= 20
    assert "ALLOW BTC/USDT" in (tmp_path / "risk.log").read_text()


@pytest.mark.parametrize(
    "change,reason",
    [
        (dict(stop=None), "stop"),
        (dict(stop=100), "stop"),
        (dict(stop=-5), "stop"),
        (dict(stop=math.nan), "stop"),
        (dict(price=math.inf), "price"),
        (dict(cash=0), "cash"),
        (dict(positions=3), "position limit"),
        (dict(day_low=9800), "daily loss"),
        (dict(equity=9800, cash=9800), "daily loss"),
        (dict(peak=math.nan), "drawdown"),
        (dict(drawdown=0), "drawdown"),
    ],
)
def test_block_logged(tmp_path, change, reason):
    assert order(tmp_path, **change) == 0
    assert reason in (tmp_path / "risk.log").read_text()


@pytest.mark.parametrize("backtest,threshold", [(0.04, 9400), (0.09, 9000)])
def test_drawdown_latches(tmp_path, backtest, threshold):
    assert not check_drawdown(tmp_path, threshold + 1, 10000, backtest)
    assert check_drawdown(tmp_path, threshold, 10000, backtest)
    assert order(tmp_path) == 0
    assert not killed(tmp_path)


def test_kill(tmp_path):
    (tmp_path / "kill.flag").touch()
    assert killed(tmp_path)
    assert order(tmp_path) == 0
    assert "kill.flag" in (tmp_path / "risk.log").read_text()
