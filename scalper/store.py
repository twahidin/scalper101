"""SQLite persistence: one file holds everything the report needs, so runs can be stopped,
resumed and analysed later."""
from __future__ import annotations

import json
import os
import sqlite3

from .classifier import Classification
from .config import MARKOUT_OFFSETS_S
from .paper import Position
from .sources import NewsItem

_MARKOUT_COLS = ["p_pub", "p_dec", "pre_news_drift_bps", "move_before_fetch_bps", "move_before_decision_bps"] + [
    f"ret_{base}_{k}" for k in MARKOUT_OFFSETS_S for base in ("pub", "dec")
]

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS news (
    uid TEXT PRIMARY KEY, source TEXT, source_id TEXT, published_at REAL, fetched_at REAL,
    headline TEXT, body TEXT, url TEXT, important INTEGER, tags TEXT,
    backlog INTEGER, dup_of TEXT
);
CREATE INDEX IF NOT EXISTS news_fetched ON news(fetched_at);
CREATE TABLE IF NOT EXISTS classifications (
    uid TEXT PRIMARY KEY, requested_at REAL, decided_at REAL, latency_s REAL,
    model_requested TEXT, model_served TEXT, cost_usd REAL, prompt_tokens INTEGER, completion_tokens INTEGER,
    ok INTEGER, error TEXT, relevant INTEGER, asset TEXT, symbol TEXT, direction TEXT, confidence REAL,
    expected_move_bps INTEGER, horizon_s INTEGER, novelty TEXT, headline_en TEXT, reason_en TEXT,
    action TEXT, raw TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT, symbol TEXT, side TEXT,
    opened_at REAL, entry_px REAL, qty REAL, notional_usd REAL, horizon_s REAL, entry_spread_bps REAL,
    stop_loss_bps REAL, take_profit_bps REAL,
    closed_at REAL, exit_px REAL, exit_reason TEXT, gross_bps REAL
);
CREATE TABLE IF NOT EXISTS markouts (
    uid TEXT, symbol TEXT, direction TEXT, confidence REAL, traded INTEGER,
    t_pub REAL, t_fetch REAL, t_dec REAL, due_at REAL, done INTEGER DEFAULT 0, error TEXT,
    {", ".join(f"{c} REAL" for c in _MARKOUT_COLS)},
    PRIMARY KEY (uid, symbol)
);
CREATE TABLE IF NOT EXISTS source_health (
    at REAL, source TEXT, polls INTEGER, errors INTEGER, new_items INTEGER,
    mean_latency_s REAL, last_error TEXT, PRIMARY KEY (at, source)
);
"""


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))
        self.db.commit()

    def known_uids(self, since: float) -> set[str]:
        rows = self.db.execute("SELECT uid FROM news WHERE fetched_at >= ?", (since,))
        return {r[0] for r in rows}

    def add_news(self, item: NewsItem, fetched_at: float, backlog: bool, dup_of: str | None) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO news VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (item.uid, item.source, item.source_id, item.published_at, fetched_at, item.headline,
             item.body, item.url, int(item.important), json.dumps(item.tags, ensure_ascii=False),
             int(backlog), dup_of),
        )
        self.db.commit()

    def add_classification(self, c: Classification, symbol: str | None, action: str) -> None:
        s = c.signal
        self.db.execute(
            "INSERT OR REPLACE INTO classifications VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (c.uid, c.requested_at, c.decided_at, c.latency_s, c.model_requested, c.model_served, c.cost_usd,
             c.prompt_tokens, c.completion_tokens, int(c.ok), c.error, int(s.relevant), s.asset, symbol,
             s.direction, s.confidence, s.expected_move_bps, s.horizon_s, s.novelty, s.headline_en,
             s.reason_en, action, c.raw[:4000]),
        )
        self.db.commit()

    def open_trade(self, p: Position) -> int:
        cur = self.db.execute(
            "INSERT INTO trades (uid, symbol, side, opened_at, entry_px, qty, notional_usd, horizon_s,"
            " entry_spread_bps, stop_loss_bps, take_profit_bps) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (p.uid, p.symbol, p.side, p.opened_at, p.entry_px, p.qty, p.notional_usd, p.horizon_s,
             p.entry_spread_bps, p.stop_loss_bps, p.take_profit_bps),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def close_trade(self, p: Position, gross_bps: float) -> None:
        self.db.execute(
            "UPDATE trades SET closed_at=?, exit_px=?, exit_reason=?, gross_bps=? WHERE id=?",
            (p.closed_at, p.exit_px, p.exit_reason, gross_bps, p.trade_id),
        )
        self.db.commit()

    def add_markout_job(self, uid: str, symbol: str, direction: str, confidence: float, traded: bool,
                        t_pub: float, t_fetch: float, t_dec: float, due_at: float) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO markouts (uid, symbol, direction, confidence, traded, t_pub, t_fetch, t_dec, due_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (uid, symbol, direction, confidence, int(traded), t_pub, t_fetch, t_dec, due_at),
        )
        self.db.commit()

    def due_markouts(self, now: float, limit: int = 20) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT * FROM markouts WHERE done=0 AND due_at<=? ORDER BY due_at LIMIT ?", (now, limit)))

    def finish_markout(self, uid: str, symbol: str, values: dict | None, error: str = "") -> None:
        if values is None:
            self.db.execute("UPDATE markouts SET done=1, error=? WHERE uid=? AND symbol=?", (error, uid, symbol))
        else:
            cols = [c for c in _MARKOUT_COLS if c in values]
            sets = ", ".join(f"{c}=?" for c in cols)
            self.db.execute(
                f"UPDATE markouts SET done=1, error='', {sets} WHERE uid=? AND symbol=?",
                [values[c] for c in cols] + [uid, symbol],
            )
        self.db.commit()

    def add_health(self, at: float, source: str, polls: int, errors: int, new_items: int,
                   mean_latency_s: float | None, last_error: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO source_health VALUES (?,?,?,?,?,?,?)",
            (at, source, polls, errors, new_items, mean_latency_s, last_error[:300]),
        )
        self.db.commit()
