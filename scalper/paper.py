"""Paper broker: fills at the real top of book (buy at ask, sell at bid) so the spread is
included; fees are applied later in the report so several fee scenarios can be compared."""
from __future__ import annotations

from dataclasses import dataclass

from .market import Quote


@dataclass
class Position:
    uid: str  # news item that triggered it
    symbol: str
    side: str  # "long" | "short"
    opened_at: float
    entry_px: float
    qty: float
    notional_usd: float
    horizon_s: float
    stop_loss_bps: float
    take_profit_bps: float
    entry_spread_bps: float = 0.0
    trade_id: int | None = None
    closed_at: float | None = None
    exit_px: float | None = None
    exit_reason: str = ""

    @property
    def sign(self) -> int:
        return 1 if self.side == "long" else -1

    def exit_price(self, q: Quote) -> float:
        return q.bid if self.side == "long" else q.ask

    def gross_bps(self, exit_px: float) -> float:
        return self.sign * (exit_px / self.entry_px - 1.0) * 1e4

    def check_exit(self, q: Quote, now: float) -> str | None:
        """Return an exit reason if this quote should close the position."""
        pnl = self.gross_bps(self.exit_price(q))
        if pnl <= -self.stop_loss_bps:
            return "stop_loss"
        if pnl >= self.take_profit_bps:
            return "take_profit"
        if now - self.opened_at >= self.horizon_s:
            return "horizon"
        return None

    def close(self, q: Quote, now: float, reason: str) -> float:
        self.exit_px = self.exit_price(q)
        self.closed_at = now
        self.exit_reason = reason
        return self.gross_bps(self.exit_px)


def open_position(uid: str, side: str, q: Quote, notional_usd: float, horizon_s: float,
                  stop_loss_bps: float, take_profit_bps: float) -> Position:
    entry = q.ask if side == "long" else q.bid
    return Position(
        uid=uid, symbol=q.symbol, side=side, opened_at=q.at, entry_px=entry,
        qty=notional_usd / entry, notional_usd=notional_usd, horizon_s=horizon_s,
        stop_loss_bps=stop_loss_bps, take_profit_bps=take_profit_bps, entry_spread_bps=q.spread_bps,
    )
