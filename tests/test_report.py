"""End-to-end over the store + report with synthetic data (no network)."""
from scalper.classifier import Classification, Signal
from scalper.config import MARKOUT_OFFSETS_S
from scalper.market import Quote
from scalper.paper import open_position
from scalper.report import build_report, write_report
from scalper.sources import NewsItem
from scalper.store import Store


def make_db(path, n_trades=3):
    st = Store(str(path))
    t0 = 1_795_800_000.0
    for i in range(n_trades):
        a = NewsItem("jin10", str(i), t0 + i * 100, "", f"【央行宣布降准{i}】测试")
        b = NewsItem("sina", str(i), t0 + i * 100, "", f"【央行宣布降准{i}】测试")
        st.add_news(a, a.published_at + 2, backlog=False, dup_of=None)
        st.add_news(b, b.published_at + 6, backlog=False, dup_of=a.uid)
        sig = Signal(relevant=True, asset="BTC", direction="long", confidence=0.7, horizon_s=60,
                     headline_en=f"PBoC cuts RRR {i}")
        c = Classification(uid=a.uid, requested_at=a.published_at + 2, decided_at=a.published_at + 4,
                           model_requested="m", model_served="x/y", cost_usd=0.0002, ok=True, signal=sig)
        st.add_classification(c, "BTCUSDT", "trade")
        p = open_position(a.uid, "long", Quote("BTCUSDT", 100.0, 100.01, a.published_at + 4), 1000, 60, 60, 150)
        p.trade_id = st.open_trade(p)
        gross = p.close(Quote("BTCUSDT", 100.2 - i * 0.1, 100.21, a.published_at + 64), a.published_at + 64, "horizon")
        st.close_trade(p, gross)
        st.add_markout_job(a.uid, "BTCUSDT", "long", 0.7, True, a.published_at, a.published_at + 2,
                           a.published_at + 4, 0)
        vals = {"p_pub": 100.0, "p_dec": 100.05, "pre_news_drift_bps": 0.0, "move_before_fetch_bps": 2.0,
                "move_before_decision_bps": 5.0}
        vals.update({f"ret_{b}_{k}": 10.0 - i for k in MARKOUT_OFFSETS_S for b in ("pub", "dec")})
        st.finish_markout(a.uid, "BTCUSDT", vals)
    bad = Classification(uid="jin10:x", requested_at=t0, decided_at=t0 + 30, model_requested="m", error="Timeout")
    st.add_classification(bad, None, "error")
    st.add_health(t0, "jin10", 20, 1, 3, 0.8, "")
    st.close()


def test_report_renders_all_sections(tmp_path):
    db = tmp_path / "t.sqlite"
    make_db(db)
    text = build_report(str(db))
    for heading in ("## 1. Feeds", "## 2. LLM classifier", "## 3. Signal quality", "## 4. Paper trades", "## 5. Verdict"):
        assert heading in text
    assert "Not enough data" in text  # 3 trades < 30
    assert "| jin10 |" in text and "`x/y` ×3" in text
    assert "net of spot taker (0.10%)" in text
    out = write_report(str(db), str(tmp_path / "r.md"))
    assert out == str(tmp_path / "r.md")
    assert "## 5. Verdict" in (tmp_path / "r.md").read_text("utf-8")


def test_first_reporter_ignores_startup_backlog(tmp_path):
    db = tmp_path / "b.sqlite"
    make_db(db, n_trades=2)  # two live stories, jin10 first on both
    st = Store(str(db))
    old = NewsItem("eastmoney", "old", 1_795_700_000.0, "", "【旧闻】启动时已在列表中")
    copy = NewsItem("sina", "old", 1_795_700_000.0, "", "【旧闻】启动时已在列表中")
    st.add_news(old, 1_795_800_000.0, backlog=True, dup_of=None)
    st.add_news(copy, 1_795_800_000.1, backlog=True, dup_of=old.uid)
    st.close()
    feeds = build_report(str(db)).split("## 2.")[0]
    row = {line.split("|")[1].strip(): line for line in feeds.splitlines() if line.startswith("| ")}
    assert row["jin10"].split("|")[9].strip() == "2"
    assert row["eastmoney"].split("|")[9].strip() == "0"


def test_report_on_empty_db(tmp_path):
    db = tmp_path / "empty.sqlite"
    Store(str(db)).close()
    text = build_report(str(db))
    assert "no news stored yet" in text and "no closed trades yet" in text
