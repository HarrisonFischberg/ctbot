"""The same closed-bar decisions drive historical and forward paper runs."""

import pandas as pd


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
    raise ValueError("Unsupported strategy")
