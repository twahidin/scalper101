"""Runtime configuration. Everything has a default; a few values come from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

# Horizons (seconds) at which every directional signal is marked to market, both from the
# moment the news was published and from the moment our decision was made.
MARKOUT_OFFSETS_S: tuple[int, ...] = (10, 30, 60, 300, 900)

# Round-trip cost scenarios used by the report, in basis points per side.
FEE_SCENARIOS_BPS: dict[str, float] = {
    "spot taker (0.10%)": 10.0,
    "spot taker + BNB discount (0.075%)": 7.5,
    "USD-M futures taker (0.05%)": 5.0,
}


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


@dataclass
class Config:
    # On Railway, SCALPER_DB_PATH points at the persistent volume (e.g. /data/forward_test.sqlite).
    db_path: str = field(default_factory=lambda: _env("SCALPER_DB_PATH", "data/forward_test.sqlite"))
    log_path: str = ""  # default: run.log next to the database
    # Every N seconds the running service logs a full report (0 = off). Readable in Railway logs.
    report_every_s: float = field(default_factory=lambda: float(_env("SCALPER_REPORT_EVERY_S", "21600")))

    # --- LLM (OpenRouter, OpenAI-compatible API) ---
    model: str = field(default_factory=lambda: _env("OPENROUTER_MODEL", "typesafe/jev-router"))
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # In the cloud environment the real key is injected by the network proxy, so any
    # placeholder works; locally, export OPENROUTER_API_KEY.
    openrouter_api_key: str = field(default_factory=lambda: _env("OPENROUTER_API_KEY", "proxy-injected"))
    reasoning_effort: str = "low"
    llm_max_tokens: int = 1200
    llm_timeout_s: float = 30.0
    llm_workers: int = 8

    # --- Market data ---
    binance_data_url: str = field(default_factory=lambda: _env("BINANCE_DATA_URL", "https://data-api.binance.vision"))
    quote_asset: str = "USDT"

    # --- News ingestion ---
    # A first-seen item older than this (publication -> fetch) is stored but not classified.
    backlog_age_s: float = 600.0
    dedup_window_s: float = 3600.0

    # --- Paper-trading rules ---
    trading_mode: str = field(default_factory=lambda: _env("TRADING_MODE", "paper"))
    min_confidence: float = 0.6
    max_signal_age_s: float = 120.0  # publication -> decision; older news is not traded
    notional_usd: float = 1000.0
    max_open_positions: int = 5
    stop_loss_bps: float = 60.0
    take_profit_bps: float = 150.0
    min_horizon_s: int = 30
    max_horizon_s: int = 900
    monitor_interval_s: float = 2.0

    def __post_init__(self) -> None:
        if not self.log_path:
            self.log_path = os.path.join(os.path.dirname(self.db_path) or ".", "run.log")

    def validate(self) -> None:
        if self.trading_mode.lower() != "paper":
            raise SystemExit(
                f"TRADING_MODE={self.trading_mode!r}: this harness only paper-trades. "
                "It has no code path that places real orders."
            )
