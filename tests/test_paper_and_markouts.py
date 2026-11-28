import pytest

from scalper.market import PriceSeries, Quote
from scalper.markouts import compute_markouts, markout_window
from scalper.paper import open_position


def q(bid, ask, at=0.0):
    return Quote("BTCUSDT", bid, ask, at)


def test_long_fills_at_ask_exits_at_bid():
    p = open_position("n:1", "long", q(99.0, 100.0), 1000, 60, 60, 150)
    assert p.entry_px == 100.0 and p.qty == pytest.approx(10.0)
    assert p.check_exit(q(100.5, 100.6, 10), 10) is None
    assert p.close(q(100.5, 100.6, 10), 10, "manual") == pytest.approx(50.0)


def test_short_pnl_sign_and_stop_loss():
    p = open_position("n:1", "short", q(100.0, 100.1), 1000, 600, 60, 150)
    assert p.entry_px == 100.0
    assert p.check_exit(q(100.5, 100.7, 5), 5) == "stop_loss"  # buy back at 100.7 = -70 bps
    assert p.gross_bps(99.0) == pytest.approx(100.0)


def test_take_profit_and_horizon():
    p = open_position("n:1", "long", q(100.0, 100.0), 1000, 30, 60, 150)
    assert p.check_exit(q(101.6, 101.7, 5), 5) == "take_profit"
    assert p.check_exit(q(100.1, 100.2, 31), 31) == "horizon"


def series_from(prices_by_second: dict[int, float]) -> PriceSeries:
    # kline row: [open_ms, open, high, low, close, ...]
    return PriceSeries([[s * 1000, "0", "0", "0", str(p)] for s, p in prices_by_second.items()])


def test_price_asof_uses_last_closed_candle():
    ps = series_from({100: 1.0, 101: 2.0, 102: 3.0})
    assert ps.price_asof(100.5) is None  # candle 100 closes at 101
    assert ps.price_asof(101.0) == 1.0
    assert ps.price_asof(102.9) == 2.0
    assert ps.price_asof(103.5) == 3.0
    assert ps.price_asof(500) is None  # beyond the fetched data: unknown, not the last close


def test_compute_markouts_signs_and_latency_cost():
    # Price flat at 100 until publication (t=1000), jumps to 101 by t=1005, 102 from t=1060 on.
    prices = {s: 100.0 for s in range(900, 1000)}
    prices.update({s: 101.0 for s in range(1000, 1060)})
    prices.update({s: 102.0 for s in range(1060, 2000)})
    ps = series_from(prices)
    m = compute_markouts(ps, "long", t_pub=1000, t_fetch=1003, t_dec=1006)
    assert m["p_pub"] == 100.0 and m["p_dec"] == 101.0
    assert m["pre_news_drift_bps"] == pytest.approx(0.0)
    assert m["move_before_decision_bps"] == pytest.approx(100.0)  # 1% gone before we could act
    assert m["ret_pub_10"] == pytest.approx(100.0)
    assert m["ret_dec_60"] == pytest.approx((102 / 101 - 1) * 1e4)
    short = compute_markouts(ps, "short", 1000, 1003, 1006)
    assert short["ret_pub_10"] == pytest.approx(-100.0)


def test_markout_window_covers_pre_and_max_horizon():
    start, end = markout_window(1000, 1010)
    assert start <= 1000 - 60 and end >= 1010 + 900
