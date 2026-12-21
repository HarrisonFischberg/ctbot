"""Fixed long-only limits for the isolated hourly paper desk."""

import math
from datetime import UTC, datetime
from pathlib import Path

RISK = 0.005
MAX_POSITIONS = 3
DAILY_LOSS = 0.02
MAX_DRAWDOWN = 0.10
FEE = SLIPPAGE = 0.001


def _log(root: Path, message: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with (root / "risk.log").open("a", encoding="utf-8") as log:
        log.write(f"{datetime.now(UTC).isoformat()} {message}\n")


def _flag(path: Path) -> bool:
    # Even a dangling symlink counts. Propagate unreadable state to fail closed.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def killed(root: Path) -> bool:
    return _flag(root / "kill.flag")


def _positive(value: float) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def check_drawdown(root: Path, equity: float, peak: float, drawdown: float) -> bool:
    """Latch a breach until operator review, including across process restarts."""
    flag = root / "drawdown.flag"
    if _flag(flag):
        return True
    if not all(map(_positive, (equity, peak, drawdown))) or equity > peak or drawdown > 1:
        _log(root, "BLOCK portfolio invalid drawdown inputs")
        return True
    limit = min(MAX_DRAWDOWN, 1.5 * drawdown)
    if equity <= peak * (1 - limit):
        message = f"BLOCK portfolio drawdown limit {limit:g} equity={equity:g} peak={peak:g}"
        _log(root, message)
        flag.write_text(message + "\n", encoding="utf-8")
        return True
    return False


def size(
    root: Path,
    market: str,
    *,
    price: float,
    stop: float,
    equity: float,
    cash: float,
    day_start: float,
    day_low: float,
    peak: float,
    positions: int,
    drawdown: float,
) -> float:
    """Return the only allowed quantity, or zero. Stop is an absolute trigger price."""

    def reject(reason: str) -> float:
        _log(root, f"BLOCK {market} {reason}")
        return 0.0

    if killed(root):
        return reject("kill.flag")
    if check_drawdown(root, equity, peak, drawdown):
        return reject("drawdown halt")
    if not all(map(_positive, (day_start, day_low))):
        return reject("invalid daily marks")
    if min(day_low, equity) <= day_start * (1 - DAILY_LOSS):
        return reject("daily loss limit")
    if type(positions) is not int or not 0 <= positions < MAX_POSITIONS:
        return reject("position limit")
    if not _positive(price) or not _positive(stop) or stop >= price:
        return reject("invalid price or stop")
    if not _positive(cash) or cash > equity:
        return reject("invalid or insufficient cash")

    # Risk includes both legs. A gap through the trigger can still cost more.
    cost = price * (1 + SLIPPAGE) * (1 + FEE)
    proceeds = stop * (1 - SLIPPAGE) * (1 - FEE)
    quantity = min(equity * RISK / (cost - proceeds), cash / cost)
    if not _positive(quantity):
        return reject("invalid quantity")
    quantity = math.nextafter(quantity, 0.0)
    if quantity == 0:
        return reject("quantity underflow")
    _log(root, f"ALLOW {market} quantity={quantity} price={price} stop={stop}")
    return quantity
