"""Markouts: how price moved around each directional signal, independent of trading rules.

All returns are signed in the predicted direction and expressed in bps, so positive = the
call was right. Two clocks are compared:
  * from publication (t_pub): the edge a zero-latency trader would have had;
  * from our decision (t_dec): the edge actually available to this system.
`move_before_decision_bps` is the part of the move we missed while fetching + thinking."""
from __future__ import annotations

from .config import MARKOUT_OFFSETS_S
from .market import PriceSeries

PRE_WINDOW_S = 60


def markout_window(t_pub: float, t_dec: float) -> tuple[float, float]:
    """Binance-clock range of 1s klines needed for one signal."""
    start = min(t_pub, t_dec) - PRE_WINDOW_S - 2
    end = max(t_pub, t_dec) + max(MARKOUT_OFFSETS_S) + 2
    return start, end


def _ret(sign: int, p_from: float | None, p_to: float | None) -> float | None:
    if not p_from or not p_to:
        return None
    return sign * (p_to / p_from - 1.0) * 1e4


def compute_markouts(series: PriceSeries, direction: str, t_pub: float, t_fetch: float, t_dec: float) -> dict:
    """Times are Binance-clock epoch seconds. Publication time is clamped to the fetch time
    in case the source's clock runs ahead of ours."""
    sign = 1 if direction == "long" else -1
    t_pub = min(t_pub, t_fetch)
    p_pre60 = series.price_asof(t_pub - PRE_WINDOW_S)
    p_pub = series.price_asof(t_pub)
    p_fetch = series.price_asof(t_fetch)
    p_dec = series.price_asof(t_dec)
    out: dict = {
        "p_pub": p_pub,
        "p_dec": p_dec,
        "pre_news_drift_bps": _ret(sign, p_pre60, p_pub),
        "move_before_fetch_bps": _ret(sign, p_pub, p_fetch),
        "move_before_decision_bps": _ret(sign, p_pub, p_dec),
    }
    for k in MARKOUT_OFFSETS_S:
        out[f"ret_pub_{k}"] = _ret(sign, p_pub, series.price_asof(t_pub + k))
        out[f"ret_dec_{k}"] = _ret(sign, p_dec, series.price_asof(t_dec + k))
    return out
