"""Forward-test loop: poll feeds -> dedupe -> classify -> paper trade + markouts."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from collections import defaultdict

import httpx

from .classifier import Classification, Classifier
from .config import MARKOUT_OFFSETS_S, Config
from .dedup import Deduper
from .market import BinanceData
from .markouts import compute_markouts, markout_window
from .paper import Position, open_position
from .report import write_report
from .sources import NewsItem, Source
from .store import Store

log = logging.getLogger("scalper")

FIRST_POLL_FRESH_S = 60.0  # on a source's first poll, only items younger than this are treated as live


class Runner:
    def __init__(self, cfg: Config, sources: list[Source], store: Store, http: httpx.AsyncClient,
                 market: BinanceData, classifier: Classifier, trade: bool = True):
        self.cfg = cfg
        self.sources = sources
        self.store = store
        self.http = http
        self.market = market
        self.classifier = classifier
        self.trade_enabled = trade
        self.queue: asyncio.Queue[tuple[NewsItem, float]] = asyncio.Queue()
        self.deduper = Deduper(window_s=cfg.dedup_window_s)
        self.seen: set[str] = set()
        self.positions: dict[str, Position] = {}
        self.monitors: set[asyncio.Task] = set()
        self.stop = asyncio.Event()
        self.health: dict[str, dict] = defaultdict(lambda: {"polls": 0, "errors": 0, "new": 0, "lat": 0.0, "err": ""})
        self.stats = defaultdict(float)

    # ---------- helpers ----------
    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stop.wait(), timeout=max(seconds, 0))

    # ---------- ingestion ----------
    async def poll_source(self, src: Source) -> None:
        primed = False
        while not self.stop.is_set():
            t0 = time.time()
            h = self.health[src.name]
            h["polls"] += 1
            try:
                items = await src.fetch(self.http)
            except Exception as exc:  # network, HTTP status, or a changed payload format
                h["errors"] += 1
                h["err"] = f"{type(exc).__name__}: {exc}"[:200]
                if h["errors"] in (1, 10, 100) or h["errors"] % 1000 == 0:
                    log.warning("source %s failing (%d errors): %s", src.name, h["errors"], h["err"])
                await self._sleep(src.poll_interval_s * min(1 + h["errors"] // 5, 6))
                continue
            fetched_at = time.time()
            h["lat"] += fetched_at - t0
            for item in sorted(items, key=lambda i: i.published_at):
                if item.uid in self.seen:
                    continue
                self.seen.add(item.uid)
                h["new"] += 1
                age = fetched_at - item.published_at
                backlog = age > (self.cfg.backlog_age_s if primed else FIRST_POLL_FRESH_S)
                dup_of = self.deduper.check(item.uid, item.source, item.headline, fetched_at)
                self.store.add_news(item, fetched_at, backlog, dup_of)
                if not backlog and dup_of is None:
                    self.queue.put_nowait((item, fetched_at))
                    log.info("NEW  %-12s +%5.1fs  %s", item.source, age, item.headline[:90])
            primed = True
            await self._sleep(src.poll_interval_s - (time.time() - t0))

    # ---------- classification + decision ----------
    async def classify_worker(self) -> None:
        while True:
            item, fetched_at = await self.queue.get()
            try:
                c = await self.classifier.classify(item)
                symbol, action = await self.decide(item, fetched_at, c)
                self.store.add_classification(c, symbol, action)
                self.stats["classified"] += 1
                self.stats["cost"] += c.cost_usd or 0.0
                if not c.ok:
                    self.stats["llm_errors"] += 1
                    log.warning("LLM  error for %s after %.1fs: %s", item.uid, c.latency_s, c.error)
                elif c.signal.relevant:
                    s = c.signal
                    self.stats["relevant"] += 1
                    log.info("SIG  %-5s %-5s conf=%.2f move=%sbps h=%ss %.1fs [%s] -> %s | %s",
                             s.asset, s.direction, s.confidence, s.expected_move_bps, s.horizon_s,
                             c.latency_s, c.model_served, action, s.headline_en[:80])
            except Exception:
                log.exception("worker failed on %s", item.uid)
            finally:
                self.queue.task_done()

    async def decide(self, item: NewsItem, fetched_at: float, c: Classification) -> tuple[str | None, str]:
        if not c.ok:
            return None, "error"
        s = c.signal
        if not s.directional:
            return None, "none"
        symbol = self.market.symbol_for(s.asset)
        if symbol is None:
            return None, f"skip:untradable:{s.asset}"

        t_pub = item.published_at  # source clock, assumed ~true time
        t_fetch = self.market.to_exchange_time(fetched_at)
        t_dec = self.market.to_exchange_time(c.decided_at)
        age = t_dec - t_pub

        reason = None
        if not self.trade_enabled:
            reason = "skip:trading_disabled"
        elif self.stop.is_set():
            reason = "skip:shutdown"
        elif s.novelty != "new":
            reason = f"skip:novelty:{s.novelty}"
        elif s.confidence < self.cfg.min_confidence:
            reason = "skip:low_confidence"
        elif age > self.cfg.max_signal_age_s:
            reason = "skip:stale"
        elif symbol in self.positions:
            reason = "skip:position_open"
        elif len(self.positions) >= self.cfg.max_open_positions:
            reason = "skip:max_positions"

        traded = False
        if reason is None:
            try:
                q = await self.market.quote(symbol)
                horizon = min(max(s.horizon_s, self.cfg.min_horizon_s), self.cfg.max_horizon_s)
                pos = open_position(item.uid, s.direction, q, self.cfg.notional_usd, horizon,
                                    self.cfg.stop_loss_bps, self.cfg.take_profit_bps)
                pos.trade_id = self.store.open_trade(pos)
                self.positions[symbol] = pos
                task = asyncio.create_task(self.monitor(pos))
                self.monitors.add(task)
                task.add_done_callback(self.monitors.discard)
                traded = True
                log.info("OPEN #%d %s %s @ %.6g (spread %.1fbps, %.1fs after publication)",
                         pos.trade_id, pos.side, symbol, pos.entry_px, pos.entry_spread_bps, age)
            except httpx.HTTPError as exc:
                reason = f"skip:quote_error:{type(exc).__name__}"

        due = c.decided_at + max(MARKOUT_OFFSETS_S) + 15
        self.store.add_markout_job(item.uid, symbol, s.direction, s.confidence, traded, t_pub, t_fetch, t_dec, due)
        return symbol, "trade" if traded else (reason or "none")

    # ---------- paper positions ----------
    async def monitor(self, pos: Position) -> None:
        failures = 0
        while True:
            await self._sleep(self.cfg.monitor_interval_s)
            try:
                q = await self.market.quote(pos.symbol)
            except httpx.HTTPError:
                failures += 1
                if failures % 10 == 1:
                    log.warning("quote failures for open %s: %d", pos.symbol, failures)
                continue
            reason = "shutdown" if self.stop.is_set() else pos.check_exit(q, time.time())
            if reason:
                gross = pos.close(q, time.time(), reason)
                self.store.close_trade(pos, gross)
                self.positions.pop(pos.symbol, None)
                self.stats["trades_closed"] += 1
                log.info("CLOSE #%d %s %s %s gross=%+.1fbps after %.0fs",
                         pos.trade_id, pos.side, pos.symbol, reason, gross, pos.closed_at - pos.opened_at)
                return

    # ---------- markouts ----------
    async def markout_pass(self) -> int:
        done = 0
        for row in self.store.due_markouts(time.time()):
            start, end = markout_window(row["t_pub"], row["t_dec"])
            try:
                series = await self.market.klines_1s(row["symbol"], start, end)
            except httpx.HTTPError as exc:
                log.warning("klines failed for %s %s: %s (will retry)", row["uid"], row["symbol"], exc)
                continue
            if len(series) == 0:
                self.store.finish_markout(row["uid"], row["symbol"], None, "no klines")
                continue
            values = compute_markouts(series, row["direction"], row["t_pub"], row["t_fetch"], row["t_dec"])
            self.store.finish_markout(row["uid"], row["symbol"], values)
            done += 1
        return done

    async def markout_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self.markout_pass()
            except Exception:
                log.exception("markout pass failed")
            await self._sleep(15)

    # ---------- housekeeping ----------
    def flush_health(self) -> None:
        at = round(time.time(), 3)
        for name, h in self.health.items():
            if not h["polls"]:
                continue
            ok_polls = h["polls"] - h["errors"]
            self.store.add_health(at, name, int(h["polls"]), int(h["errors"]), int(h["new"]),
                                  h["lat"] / ok_polls if ok_polls else None, h["err"])
            h.update(polls=0, errors=0, new=0, lat=0.0)

    async def housekeeping(self) -> None:
        last_clock = last_symbols = time.time()
        while not self.stop.is_set():
            await self._sleep(60)
            if self.stop.is_set():
                break
            self.flush_health()
            log.info("STAT queue=%d open=%d classified=%d relevant=%d llm_errors=%d closed=%d cost=$%.4f",
                     self.queue.qsize(), len(self.positions), self.stats["classified"], self.stats["relevant"],
                     self.stats["llm_errors"], self.stats["trades_closed"], self.stats["cost"])
            with contextlib.suppress(httpx.HTTPError):
                if time.time() - last_clock > 600:
                    self.store.set_meta("clock_offset_s", await self.market.sync_clock())
                    last_clock = time.time()
                if time.time() - last_symbols > 3600:
                    await self.market.load_symbols()
                    last_symbols = time.time()

    async def report_loop(self) -> None:
        """Log a full report periodically, so results are readable from the service logs."""
        if self.cfg.report_every_s <= 0:
            return
        while not self.stop.is_set():
            await self._sleep(self.cfg.report_every_s)
            if self.stop.is_set():
                break
            try:
                path = await asyncio.to_thread(write_report, self.cfg.db_path, None, self.cfg)
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                log.info("REPORT begin (%s)", path)
                for line in text.splitlines():
                    log.info("REPORT %s", line)
                log.info("REPORT end")
            except Exception:
                log.exception("periodic report failed")

    async def wait_for_llm(self) -> None:
        """Block (instead of crash-looping) until the LLM accepts our credentials."""
        probe = NewsItem("preflight", "0", time.time(), "", "【测试】系统启动自检，请判定为无关。")
        while not self.stop.is_set():
            c = await self.classifier.classify(probe)
            if c.ok:
                log.info("LLM preflight ok: %.1fs via %s", c.latency_s, c.model_served)
                return
            if c.error.startswith(("AuthenticationError", "PermissionDeniedError")):
                log.error("LLM rejected the API key (%s). Set OPENROUTER_API_KEY; retrying in 5 minutes.", c.error[:120])
                await self._sleep(300)
            else:
                log.warning("LLM preflight failed (%s); starting anyway, items will be retried as they arrive.", c.error[:120])
                return

    # ---------- lifecycle ----------
    async def run(self, duration_s: float | None) -> None:
        self.cfg.validate()
        offset = await self.market.sync_clock()
        symbols = await self.market.load_symbols()
        self.seen = self.store.known_uids(since=time.time() - 2 * 86400)
        self.store.set_meta("clock_offset_s", offset)
        self.store.set_meta("last_run_started", time.time())
        self.store.set_meta("config", {k: v for k, v in vars(self.cfg).items() if "key" not in k})
        log.info("start: model=%s sources=%d symbols=%d clock_offset=%+.3fs trade=%s duration=%s",
                 self.cfg.model, len(self.sources), len(symbols), offset, self.trade_enabled,
                 f"{duration_s:.0f}s" if duration_s else "until stopped")

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self.stop.set)

        await self.wait_for_llm()
        if self.stop.is_set():
            return
        tasks = [asyncio.create_task(self.poll_source(s)) for s in self.sources]
        workers = [asyncio.create_task(self.classify_worker()) for _ in range(self.cfg.llm_workers)]
        tasks += [asyncio.create_task(self.markout_loop()), asyncio.create_task(self.housekeeping()),
                  asyncio.create_task(self.report_loop())]
        if duration_s:
            loop.call_later(duration_s, self.stop.set)

        await self.stop.wait()
        log.info("stopping: draining %d queued items, closing %d open positions", self.queue.qsize(), len(self.positions))
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.queue.join(), timeout=self.cfg.llm_timeout_s + 5)
        if self.monitors:
            await asyncio.wait(set(self.monitors), timeout=self.cfg.monitor_interval_s * 5 + 10)
        for t in tasks + workers:
            t.cancel()
        await asyncio.gather(*tasks, *workers, return_exceptions=True)
        self.flush_health()
        self.store.set_meta("last_run_stopped", time.time())
        log.info("stopped. classified=%d relevant=%d cost=$%.4f. Pending markouts finish on the next run "
                 "or with `python -m scalper markouts`.", self.stats["classified"], self.stats["relevant"],
                 self.stats["cost"])
