"""Binance public market data (no API key): best bid/ask quotes and 1-second klines."""
from __future__ import annotations

import bisect
import time
from dataclasses import dataclass

import httpx


@dataclass
class Quote:
    symbol: str
    bid: float
    ask: float
    at: float  # local epoch seconds when received

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> float:
        return (self.ask - self.bid) / self.mid * 1e4


class PriceSeries:
    """1-second closes; price_asof(t) = close of the last candle that finished at or before t."""

    def __init__(self, klines: list[list]):
        rows = sorted((int(k[0]), float(k[4])) for k in klines)
        self.open_ms = [r[0] for r in rows]
        self.close = [r[1] for r in rows]

    def __len__(self) -> int:
        return len(self.open_ms)

    def price_asof(self, t: float) -> float | None:
        """t is Binance-clock epoch seconds. None if t is outside the fetched range
        (Binance returns a candle every second, even without trades, so gaps mean missing data)."""
        # A candle opened at o (ms) closes at o + 1000; we need o + 1000 <= t*1000.
        target = int(t * 1000) - 1000
        idx = bisect.bisect_right(self.open_ms, target) - 1
        if idx < 0 or target - self.open_ms[idx] > 1000:
            return None
        return self.close[idx]


class BinanceData:
    def __init__(self, client: httpx.AsyncClient, base_url: str, quote_asset: str = "USDT"):
        self.client = client
        self.base = base_url.rstrip("/")
        self.quote_asset = quote_asset
        self.clock_offset_s = 0.0  # local clock minus Binance clock
        self.symbols: set[str] = set()

    async def _get(self, path: str, **params):
        resp = await self.client.get(f"{self.base}{path}", params=params or None)
        resp.raise_for_status()
        return resp.json()

    async def sync_clock(self) -> float:
        t0 = time.time()
        server_ms = (await self._get("/api/v3/time"))["serverTime"]
        t1 = time.time()
        self.clock_offset_s = (t0 + t1) / 2 - server_ms / 1000.0
        return self.clock_offset_s

    def to_exchange_time(self, local_t: float) -> float:
        return local_t - self.clock_offset_s

    async def load_symbols(self) -> set[str]:
        """Symbols quoted in `quote_asset` that currently have a live two-sided book."""
        rows = await self._get("/api/v3/ticker/bookTicker")
        self.symbols = {
            r["symbol"] for r in rows
            if r["symbol"].endswith(self.quote_asset) and float(r["bidPrice"]) > 0 and float(r["askPrice"]) > 0
        }
        return self.symbols

    def symbol_for(self, asset: str) -> str | None:
        sym = f"{asset.upper()}{self.quote_asset}"
        return sym if sym in self.symbols else None

    async def quote(self, symbol: str) -> Quote:
        r = await self._get("/api/v3/ticker/bookTicker", symbol=symbol)
        return Quote(symbol=symbol, bid=float(r["bidPrice"]), ask=float(r["askPrice"]), at=time.time())

    async def klines_1s(self, symbol: str, start_s: float, end_s: float) -> PriceSeries:
        """1s klines covering [start_s, end_s] in Binance-clock seconds (pages of 1000)."""
        rows: list[list] = []
        start_ms, end_ms = int(start_s * 1000), int(end_s * 1000)
        while start_ms <= end_ms:
            page = await self._get("/api/v3/klines", symbol=symbol, interval="1s",
                                   startTime=start_ms, endTime=end_ms, limit=1000)
            if not page:
                break
            rows.extend(page)
            start_ms = int(page[-1][0]) + 1000
            if len(page) < 1000:
                break
        return PriceSeries(rows)
