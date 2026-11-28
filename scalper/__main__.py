"""CLI: python -m scalper {check,run,report,markouts}"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

import httpx

from .classifier import Classifier
from .config import Config
from .market import BinanceData
from .report import build_report, write_report
from .runner import Runner
from .sources import NewsItem, default_sources
from .store import Store


def setup_logging(log_path: str, verbose: bool) -> None:
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname).1s %(message)s", "%H:%M:%S")
    # Only our own logger goes to the console/file; library request logs stay out.
    log = logging.getLogger("scalper")
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.propagate = False
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(log_path, encoding="utf-8")):
        handler.setFormatter(fmt)
        log.addHandler(handler)


def http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=10.0), follow_redirects=True,
                             limits=httpx.Limits(max_connections=20, max_keepalive_connections=10))


async def cmd_check(cfg: Config) -> int:
    """One pass over every dependency, printing what works."""
    failures = 0
    async with http_client() as http:
        print("News feeds:")
        for src in default_sources():
            t0 = time.time()
            try:
                items = await src.fetch(http)
                newest = max((i.published_at for i in items), default=None)
                age = f"newest {time.time() - newest:7.0f}s old" if newest else "no items"
                print(f"  ok   {src.name:24s} {len(items):3d} items  {age}  {time.time() - t0:4.1f}s")
            except Exception as exc:
                print(f"  FAIL {src.name:24s} {type(exc).__name__}: {str(exc)[:90]}")
        market = BinanceData(http, cfg.binance_data_url, cfg.quote_asset)
        print("Binance market data:")
        try:
            offset = await market.sync_clock()
            symbols = await market.load_symbols()
            q = await market.quote("BTCUSDT")
            series = await market.klines_1s("BTCUSDT", time.time() - offset - 60, time.time() - offset)
            print(f"  ok   clock offset {offset:+.3f}s, {len(symbols)} {cfg.quote_asset} symbols, "
                  f"BTCUSDT bid {q.bid} ask {q.ask} ({q.spread_bps:.2f}bps), {len(series)} 1s klines")
        except Exception as exc:
            failures += 1
            print(f"  FAIL {type(exc).__name__}: {exc}")
    print(f"LLM ({cfg.model}):")
    sample = NewsItem(source="check", source_id="0", published_at=time.time(), title="",
                      body="【香港证监会：批准首批以太坊现货ETF质押功能】香港证监会表示，已批准三家资产管理公司为其以太坊现货ETF提供质押服务。")
    c = await Classifier(cfg).classify(sample)
    if c.ok:
        s = c.signal
        print(f"  ok   {c.latency_s:.2f}s via {c.model_served}, cost ${c.cost_usd}: "
              f"{s.asset} {s.direction} conf={s.confidence} h={s.horizon_s}s | {s.headline_en}")
    else:
        failures += 1
        print(f"  FAIL after {c.latency_s:.1f}s: {c.error}")
    return 1 if failures else 0


async def cmd_run(cfg: Config, minutes: float | None, trade: bool, only: list[str] | None) -> int:
    sources = default_sources()
    if only:
        sources = [s for s in sources if s.name in only]
        if not sources:
            raise SystemExit(f"no sources match {only}")
    store = Store(cfg.db_path)
    try:
        async with http_client() as http:
            market = BinanceData(http, cfg.binance_data_url, cfg.quote_asset)
            runner = Runner(cfg, sources, store, http, market, Classifier(cfg), trade=trade)
            await runner.run(minutes * 60 if minutes else None)
    finally:
        store.close()
    return 0


async def cmd_markouts(cfg: Config) -> int:
    store = Store(cfg.db_path)
    try:
        async with http_client() as http:
            market = BinanceData(http, cfg.binance_data_url, cfg.quote_asset)
            runner = Runner(cfg, [], store, http, market, Classifier(cfg))
            done = await runner.markout_pass()
            pending = store.db.execute("SELECT COUNT(*) FROM markouts WHERE done=0").fetchone()[0]
            print(f"computed {done} markouts; {pending} still pending (not yet 15 minutes old)")
    finally:
        store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m scalper", description=__doc__)
    p.add_argument("--db", default=None, help="SQLite path (default data/forward_test.sqlite)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="test every feed, Binance data and the LLM once")
    r = sub.add_parser("run", help="run the forward test")
    r.add_argument("--minutes", type=float, default=None, help="stop after N minutes (default: until Ctrl-C)")
    r.add_argument("--no-trade", action="store_true", help="classify + markouts only, no paper trades")
    r.add_argument("--sources", default=None, help="comma-separated source names to use")
    rep = sub.add_parser("report", help="write a Markdown report from the database")
    rep.add_argument("--out", default=None, help="output path (default data/reports/report_<time>.md)")
    rep.add_argument("--stdout", action="store_true", help="print instead of writing a file")
    sub.add_parser("markouts", help="compute markouts that came due after a run stopped")
    args = p.parse_args(argv)

    cfg = Config()
    if args.db:
        cfg.db_path = args.db
        cfg.log_path = os.path.join(os.path.dirname(args.db) or ".", "run.log")

    if args.cmd == "check":
        return asyncio.run(cmd_check(cfg))
    if args.cmd == "run":
        cfg.validate()
        setup_logging(cfg.log_path, args.verbose)
        only = [s.strip() for s in args.sources.split(",")] if args.sources else None
        return asyncio.run(cmd_run(cfg, args.minutes, not args.no_trade, only))
    if args.cmd == "markouts":
        return asyncio.run(cmd_markouts(cfg))
    if args.cmd == "report":
        if not os.path.exists(cfg.db_path):
            raise SystemExit(f"no database at {cfg.db_path}; run `python -m scalper run` first")
        if args.stdout:
            print(build_report(cfg.db_path, cfg))
        else:
            path = write_report(cfg.db_path, args.out, cfg)
            print(build_report(cfg.db_path, cfg))
            print(f"\nwritten to {path}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
