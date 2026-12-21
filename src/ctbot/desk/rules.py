"""The same closed-bar decisions drive historical and forward paper runs."""

from collections.abc import Iterable, Iterator

import numpy as np
import pandas as pd

_SIGNALS = {
    "momentum": "Test continuation of a positive close-to-close return",
    "rebound": "Test a rising close after a negative return",
    "discount": "Test reversion from below the volume-weighted closing price",
    "upper": "Test persistence in the upper quarter of the trading range",
    "lower": "Test reversion from the lower quarter of the trading range",
    "accumulation": "Test follow-through when rising bars carry more volume",
    "pullback": "Test a one-hour pullback above the mean closing price",
    "sweep": "Test recovery after undercutting the prior low and closing back above it",
    "expansion": "Test a bullish candle wider than the mean hourly range",
    "compression": "Test a rising close after a narrower than average prior candle",
}
_FILTERS = {
    "trend": "a prior close above the moving average",
    "busy": "above-average volume",
    "quiet": "below-average volume",
    "strength": "a prior close above the range midpoint",
    "calm": "a below-average absolute hourly return",
    "pressure": "more rising than falling closes",
}
_VARIANTS = {signal: (signal, None, None) for signal in _SIGNALS}
for _hours in (6, 18, 36, 72, 168):
    for _filter in _FILTERS:
        for _signal in _SIGNALS:
            _VARIANTS[f"{_signal}_{_filter}_{_hours}h"] = (_signal, _filter, _hours)

FAMILIES = {
    name: _SIGNALS[signal]
    + (f" with {_FILTERS[condition]} over {hours}h" if condition else "")
    + " after costs."
    for name, (signal, condition, hours) in _VARIANTS.items()
}
_WINDOWS = range(4, 241)


def candidates(markets: Iterable[str]) -> Iterator[tuple[str, str, int]]:
    """Interleave markets, signal families and horizons in a fixed, data-blind order."""
    markets = tuple(dict.fromkeys(markets))
    names = tuple(FAMILIES)
    total = len(names) * len(_WINDOWS)
    # A stride coprime to both dimensions visits every rule once per market.
    for step in range(total):
        for offset, market in enumerate(markets):
            index = (step * 3121 + offset * 953) % total
            family, window = divmod(index, len(_WINDOWS))
            yield market, names[family], _WINDOWS[window]


def _mean(series: pd.Series, window: int) -> pd.Series:
    """Use the exact same summation on a full history and a trailing engine slice."""
    out = np.full(len(series), np.nan)
    if len(series) > window:
        blocks = np.lib.stride_tricks.sliding_window_view(series.to_numpy(dtype=float)[:-1], window)
        out[window:] = blocks.mean(axis=1)
    return pd.Series(out, index=series.index)


def _signal(bars, name, n):
    close = bars["close"]
    previous = close.shift()
    if name == "momentum":
        return close > close.shift(n)
    if name == "rebound":
        return (close > previous) & (previous < previous.shift(n))
    if name == "discount":
        volume = bars["volume"]
        return close * _mean(volume, n) < _mean(close * volume, n)
    if name == "accumulation":
        return _mean(np.sign(close.diff()) * bars["volume"], n) > 0
    if name == "pullback":
        return (close < previous) & (close > _mean(close, n))
    low = bars["low"].shift().rolling(n).min()
    if name == "sweep":
        return (bars["low"] < low) & (close > low)
    if name in ("upper", "lower"):
        high = bars["high"].shift().rolling(n).max()
        if name == "upper":
            return close > low + 0.75 * (high - low)
        return close < low + 0.25 * (high - low)
    width = bars["high"] - bars["low"]
    if name == "expansion":
        return (close > bars["open"]) & (width > _mean(width, n))
    if name == "compression":
        return (close > previous) & (width.shift() < _mean(width.shift(), n))
    raise ValueError("Unsupported signal")


def _filter_signal(bars, name, n):
    close = bars["close"]
    if name == "trend":
        return close.shift() > _mean(close, n)
    if name in ("busy", "quiet"):
        volume = bars["volume"]
        average = _mean(volume, n)
        return volume > average if name == "busy" else volume < average
    if name == "strength":
        high = bars["high"].shift().rolling(n).max()
        low = bars["low"].shift().rolling(n).min()
        return close.shift() > (high + low) / 2
    if name == "calm":
        move = close.pct_change(fill_method=None).abs()
        return move < _mean(move, n)
    if name == "pressure":
        return _mean(np.sign(close.diff()), n) > 0
    raise ValueError("Unsupported filter")


def target(bars: pd.DataFrame, card: dict) -> pd.Series:
    close = bars["close"]
    window = card["window"]
    if type(window) is not int or not 2 <= window <= 240:
        raise ValueError("Invalid hourly window")
    prior = close.shift().rolling(window)
    if card["strategy"] == "breakout":
        return close > prior.max()
    if card["strategy"] == "dip":
        return close < prior.mean() * 0.99
    if card["strategy"] not in _VARIANTS or window not in _WINDOWS:
        raise ValueError("Unsupported strategy")
    signal, condition, hours = _VARIANTS[card["strategy"]]
    desired = _signal(bars, signal, window)
    if condition:
        desired &= _filter_signal(bars, condition, hours)
    return desired
