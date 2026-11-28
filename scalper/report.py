"""Forward-test report (Markdown). Answers: which feed is fastest, how fast/cheap is the LLM,
does the signal predict direction, how much of the move is gone before we act, and does the
paper strategy beat fees."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from .config import FEE_SCENARIOS_BPS, MARKOUT_OFFSETS_S, Config

MIN_TRADES_FOR_VERDICT = 30


def _fmt(v, digits: int = 1) -> str:
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "–"
    if isinstance(v, (int, np.integer)):
        return str(int(v))
    if isinstance(v, (float, np.floating)):
        if 0 < abs(v) < 0.01:
            return f"{v:.2g}"  # small dollar costs
        return f"{v:,.{digits}f}"
    return str(v)


def md_table(df: pd.DataFrame, digits: int = 1) -> str:
    if df.empty:
        return "_no data yet_\n"
    cols = list(df.columns)
    lines = ["| " + " | ".join(str(c) for c in cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for i in range(len(df)):  # by column, so integer columns are not upcast to float
        lines.append("| " + " | ".join(_fmt(df[c].iloc[i], digits).replace("|", "/") for c in cols) + " |")
    return "\n".join(lines) + "\n"


def tstat(x: pd.Series) -> float:
    x = x.dropna()
    if len(x) < 2 or x.std(ddof=1) == 0:
        return float("nan")
    return float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x))))


def _utc(ts: float | None) -> str:
    if ts is None or (isinstance(ts, float) and math.isnan(ts)):
        return "–"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def load(db_path: str) -> dict[str, pd.DataFrame]:
    con = sqlite3.connect(db_path)
    try:
        return {t: pd.read_sql_query(f"SELECT * FROM {t}", con)
                for t in ("news", "classifications", "trades", "markouts", "source_health", "meta")}
    finally:
        con.close()


def feeds_section(news: pd.DataFrame, health: pd.DataFrame) -> str:
    if news.empty:
        return "## 1. Feeds\n\n_no news stored yet_\n"
    news = news.copy()
    news["lag_s"] = news["fetched_at"] - news["published_at"]
    news["root"] = news["dup_of"].fillna(news["uid"])
    live = news[news["backlog"] == 0]

    # First reporter per multi-source story. Only stories whose first copy arrived live count:
    # at startup every feed's backlog is fetched at once, so "first" there is just fetch order.
    multi = news.groupby("root").filter(
        lambda g: g["source"].nunique() > 1 and g.sort_values("fetched_at")["backlog"].iloc[0] == 0)
    first_counts, leads = {}, {}
    for _, g in multi.groupby("root"):
        g = g.sort_values("fetched_at")
        first = g.iloc[0]
        first_counts[first["source"]] = first_counts.get(first["source"], 0) + 1
        second = g[g["source"] != first["source"]].iloc[0]
        leads.setdefault(first["source"], []).append(second["fetched_at"] - first["fetched_at"])

    h = health.groupby("source")[["polls", "errors"]].sum() if not health.empty else pd.DataFrame()
    rows = []
    for src in sorted(news["source"].unique()):
        s_all, s_live = news[news["source"] == src], live[live["source"] == src]
        polls = int(h.loc[src, "polls"]) if src in h.index else None
        errors = int(h.loc[src, "errors"]) if src in h.index else None
        rows.append({
            "source": src,
            "polls": polls,
            "error %": (100.0 * errors / polls) if polls else None,
            "items": len(s_all),
            "live items": len(s_live),
            "dupes of other feeds": int(s_all["dup_of"].notna().sum()),
            "lag p50 s": s_live["lag_s"].median() if len(s_live) else None,
            "lag p90 s": s_live["lag_s"].quantile(0.9) if len(s_live) else None,
            "first on shared stories": first_counts.get(src, 0),
            "median lead s": float(np.median(leads[src])) if src in leads else None,
        })
    return (
        "## 1. Feeds\n\n"
        "`lag` = our fetch time minus the feed's own timestamp (live items only). "
        "`first on shared stories` counts stories carried by 2+ feeds where this feed was seen first; "
        "`median lead` is how many seconds before the next feed.\n\n" + md_table(pd.DataFrame(rows))
    )


def llm_section(cls: pd.DataFrame, news: pd.DataFrame) -> str:
    if cls.empty:
        return "## 2. LLM classifier\n\n_no classifications yet_\n"
    ok = cls[cls["ok"] == 1]
    merged = cls.merge(news[["uid", "published_at", "fetched_at"]], on="uid", how="left")
    merged["pub_to_decision_s"] = merged["decided_at"] - merged["published_at"]
    directional = merged[(merged["ok"] == 1) & (merged["relevant"] == 1) & (merged["direction"] != "none")]
    served = ok["model_served"].value_counts().head(6)
    summary = pd.DataFrame([{
        "calls": len(cls),
        "errors": int((cls["ok"] == 0).sum()),
        "latency p50 s": ok["latency_s"].median(),
        "latency p90 s": ok["latency_s"].quantile(0.9),
        "latency max s": ok["latency_s"].max(),
        "total cost $": cls["cost_usd"].fillna(0).sum(),
        "cost / call $": cls["cost_usd"].mean(),
        "relevant": int(ok["relevant"].sum()),
        "directional": len(directional),
        "publication→decision p50 s": directional["pub_to_decision_s"].median(),
        "publication→decision p90 s": directional["pub_to_decision_s"].quantile(0.9),
    }])
    actions = cls["action"].fillna("").str.replace(r":[A-Z0-9]+$", "", regex=True).value_counts()
    errors = cls.loc[cls["ok"] == 0, "error"].str.slice(0, 60).value_counts().head(5)
    out = "## 2. LLM classifier\n\n" + md_table(summary, 2) + "\n"
    out += "Models the router actually used: " + ", ".join(f"`{m}` ×{n}" for m, n in served.items()) + "\n\n"
    out += "Decisions: " + ", ".join(f"`{a}` ×{n}" for a, n in actions.items()) + "\n"
    if len(errors):
        out += "\nTop errors: " + "; ".join(f"`{e}` ×{n}" for e, n in errors.items()) + "\n"
    return out


def _markout_table(m: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for label, col in [("pre-news drift (−60s→pub)", "pre_news_drift_bps"),
                       ("move before our fetch", "move_before_fetch_bps"),
                       ("move before our decision", "move_before_decision_bps")]:
        x = m[col].dropna()
        rows.append({"measure": label, "n": len(x), "mean bps": x.mean(), "median bps": x.median(),
                     "hit %": 100 * (x > 0).mean() if len(x) else None, "t": tstat(x)})
    for k in MARKOUT_OFFSETS_S:
        for base, label in (("pub", "from publication"), ("dec", "from our decision")):
            x = m[f"ret_{base}_{k}"].dropna()
            rows.append({"measure": f"+{k}s {label}", "n": len(x), "mean bps": x.mean(), "median bps": x.median(),
                         "hit %": 100 * (x > 0).mean() if len(x) else None, "t": tstat(x)})
    return pd.DataFrame(rows)


def signal_section(mk: pd.DataFrame, cls: pd.DataFrame, cfg: Config) -> str:
    out = ("## 3. Signal quality (markouts)\n\n"
           "Returns are signed in the predicted direction, from 1-second Binance prices, **before fees and spread**. "
           "`from publication` is what a zero-latency trader could get; `from our decision` is what this system can get. "
           "|t| above ~2 is the minimum before taking a number seriously.\n\n")
    if mk.empty:
        return out + "_no markouts yet (each needs ~15 minutes after its signal)_\n"
    done = mk[(mk["done"] == 1) & (mk["error"].fillna("") == "")]
    pending = int((mk["done"] == 0).sum())
    if done.empty:
        return out + f"_{pending} markouts pending (each needs ~15 minutes after its signal)_\n"
    done = done.merge(cls[["uid", "novelty", "asset", "headline_en"]], on="uid", how="left")
    tradable = done[(done["confidence"] >= cfg.min_confidence) & (done["novelty"] == "new")]
    out += f"**All directional signals** (n={len(done)}, {pending} pending)\n\n" + md_table(_markout_table(done))
    out += (f"\n**Tradable subset**: confidence ≥ {cfg.min_confidence}, novelty = new (n={len(tradable)})\n\n"
            + md_table(_markout_table(tradable)))
    by_asset = done.groupby("asset").agg(
        n=("uid", "count"), **{"+60s from decision": ("ret_dec_60", "mean"),
                               "+300s from decision": ("ret_dec_300", "mean")}).reset_index()
    out += "\n**By asset**\n\n" + md_table(by_asset.sort_values("n", ascending=False).head(12))
    return out


def trades_section(trades: pd.DataFrame, cls: pd.DataFrame) -> tuple[str, dict]:
    out = "## 4. Paper trades\n\nFills at the live top of book (buy at ask, sell at bid), so spread is included in `gross`.\n\n"
    closed = trades[trades["closed_at"].notna()].copy() if not trades.empty else trades
    if closed.empty:
        open_n = 0 if trades.empty else int(trades["closed_at"].isna().sum())
        return out + f"_no closed trades yet ({open_n} open)_\n", {}
    closed["hold_s"] = closed["closed_at"] - closed["opened_at"]
    rows = [{"scenario": "gross (spread only)", "n": len(closed), "mean bps": closed["gross_bps"].mean(),
             "win %": 100 * (closed["gross_bps"] > 0).mean(), "t": tstat(closed["gross_bps"]),
             "total P&L $": (closed["gross_bps"] * closed["notional_usd"] / 1e4).sum()}]
    verdict = {}
    for name, fee in FEE_SCENARIOS_BPS.items():
        net = closed["gross_bps"] - 2 * fee
        rows.append({"scenario": f"net of {name}", "n": len(net), "mean bps": net.mean(),
                     "win %": 100 * (net > 0).mean(), "t": tstat(net),
                     "total P&L $": (net * closed["notional_usd"] / 1e4).sum()})
        verdict[name] = (net.mean(), net.std(ddof=1) / math.sqrt(len(net)) if len(net) > 1 else float("nan"))
    out += md_table(pd.DataFrame(rows), 2)
    out += (f"\nAverage hold {closed['hold_s'].mean():.0f}s, average entry spread "
            f"{closed['entry_spread_bps'].mean():.2f} bps. Exits: "
            + ", ".join(f"`{r}` ×{n}" for r, n in closed["exit_reason"].value_counts().items()) + "\n\n")
    recent = closed.merge(cls[["uid", "headline_en", "confidence"]], on="uid", how="left").sort_values("opened_at").tail(15)
    recent = pd.DataFrame({
        "opened": recent["opened_at"].map(lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%m-%d %H:%M:%S")),
        "symbol": recent["symbol"], "side": recent["side"], "conf": recent["confidence"],
        "gross bps": recent["gross_bps"], "exit": recent["exit_reason"],
        "headline": recent["headline_en"].fillna("").str.slice(0, 70),
    })
    out += "**Most recent trades**\n\n" + md_table(recent, 2)
    verdict["n"] = len(closed)
    return out, verdict


def verdict_section(verdict: dict, mk: pd.DataFrame, cls: pd.DataFrame, news: pd.DataFrame) -> str:
    out = "## 5. Verdict so far\n\n"
    n = verdict.get("n", 0)
    if n < MIN_TRADES_FOR_VERDICT:
        out += (f"- **Not enough data:** {n} closed trades (need ≥{MIN_TRADES_FOR_VERDICT}, ideally 100+ across "
                "different market days). Treat every number above as anecdotal.\n")
    for name, (mean, se) in ((k, v) for k, v in verdict.items() if k != "n"):
        lo, hi = mean - 1.96 * se, mean + 1.96 * se
        out += f"- Net edge after {name}: **{mean:+.1f} bps/trade** (95% CI {lo:+.1f} to {hi:+.1f}).\n"
    done = mk[(mk["done"] == 1) & mk["move_before_decision_bps"].notna()] if not mk.empty else mk
    if not done.empty:
        out += (f"- Latency cost: by the time we decided, price had already moved a median "
                f"**{done['move_before_decision_bps'].median():+.1f} bps** in the predicted direction "
                f"(mean {done['move_before_decision_bps'].mean():+.1f}).\n")
    if not cls.empty and not news.empty:
        m = cls.merge(news[["uid", "published_at"]], on="uid")
        m = m[(m["ok"] == 1) & (m["relevant"] == 1)]
        if len(m):
            out += f"- Median publication→decision time on relevant items: **{(m['decided_at'] - m['published_at']).median():.1f}s**.\n"
    out += ("- Decision rule: only consider live trading if net edge after realistic fees is positive with the CI "
            "excluding zero over 100+ trades, and the edge survives the `from our decision` markouts.\n")
    return out


def build_report(db_path: str, cfg: Config | None = None) -> str:
    cfg = cfg or Config()
    d = load(db_path)
    news, cls, trades, mk = d["news"], d["classifications"], d["trades"], d["markouts"]
    meta = {r["key"]: json.loads(r["value"]) for _, r in d["meta"].iterrows()} if not d["meta"].empty else {}
    period = (f"{_utc(news['fetched_at'].min())} → {_utc(news['fetched_at'].max())}" if not news.empty else "–")
    head = (f"# Forward-test report\n\nGenerated {_utc(time.time())} from `{db_path}`.  \n"
            f"News window: {period}.  \nModel: `{meta.get('config', {}).get('model', cfg.model)}`; "
            f"clock offset vs Binance: {meta.get('clock_offset_s', float('nan')):+.3f}s. Paper trading only.\n\n")
    trades_md, verdict = trades_section(trades, cls)
    return "\n".join([
        head, feeds_section(news, d["source_health"]), llm_section(cls, news),
        signal_section(mk, cls, cfg), trades_md, verdict_section(verdict, mk, cls, news),
    ])


def write_report(db_path: str, out_path: str | None = None, cfg: Config | None = None) -> str:
    text = build_report(db_path, cfg)
    if out_path is None:
        out_dir = os.path.join(os.path.dirname(db_path) or ".", "reports")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, datetime.now(timezone.utc).strftime("report_%Y%m%d_%H%M%S.md"))
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return out_path
