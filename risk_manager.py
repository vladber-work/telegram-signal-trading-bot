"""
All the "may we open a trade, and how large should it be" logic lives
here, separate from the code that talks to the exchange. This is on purpose:
it makes the logic easier to test and easier to review before trusting it
with real money.
"""
from dataclasses import dataclass

from config import Config

# Liquidation must be noticeably FARTHER than the stop-loss. Otherwise the position is
# liquidated before the stop triggers: the loss equals the whole margin and the trade never
# reaches the scenario the signal was built for (seen on testnet: at 25x with a stop 5% from
# entry, liquidation came at about 3.5% and every position was liquidated).
LIQUIDATION_BUFFER = 1.3          # liquidation price at least 1.3x farther than the stop
MAINTENANCE_MARGIN_RATE = 0.01    # ~1% (0.5-1%+ for altcoins on Bybit), taken with a margin


@dataclass
class SizingResult:
    quantity: float          # position size in the base asset (e.g. in BTC)
    margin_required: float   # how much USDT this position takes as margin
    leverage_used: int       # leverage actually applied (after all limits)
    leverage_requested: int = 0  # leverage before it was capped by the stop distance


class RiskManager:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def can_open_new_trade(self, open_positions_count: int, daily_pnl_pct: float) -> tuple[bool, str]:
        """
        Checks the global limits before opening a NEW trade.
        Returns (allowed, reason_if_not).
        """
        if open_positions_count >= self.cfg.max_concurrent_positions:
            return False, (
                f"Max concurrent positions reached "
                f"({open_positions_count}/{self.cfg.max_concurrent_positions})"
            )

        if daily_pnl_pct <= -abs(self.cfg.max_daily_loss_pct):
            return False, (
                f"Daily loss limit reached "
                f"({daily_pnl_pct:.2f}% <= -{self.cfg.max_daily_loss_pct}%). "
                f"No new trades until the next day."
            )

        return True, ""

    def safe_leverage(self, entry_price: float, stop_loss_price: float, requested: int) -> int:
        """
        Maximum leverage at which liquidation (roughly 1/leverage minus
        maintenance margin) stays farther than the stop-loss by LIQUIDATION_BUFFER.
        Example: stop 5% from entry -> leverage no higher than 13x.
        The exchange computes the liquidation price more precisely (it depends on the
        tier and fees): compare "Liq. Price" in the position card with the stop-loss.
        """
        stop_distance = abs(entry_price - stop_loss_price) / entry_price
        max_by_liquidation = int(1 / (stop_distance * LIQUIDATION_BUFFER + MAINTENANCE_MARGIN_RATE))
        return max(1, min(requested, self.cfg.max_leverage, max_by_liquidation))

    def calculate_position_size(
        self,
        account_balance: float,
        entry_price: float,
        stop_loss_price: float,
        signal_leverage: int,
    ) -> SizingResult:
        """
        Sizes the position so that a move from entry_price to the stop-loss loses
        RISK_PER_TRADE_PCT of the balance, regardless of the leverage stated in the signal.
        Slippage and fees come on top of that.

        Leverage is used only to compute the required margin, not to
        determine the risk: the risk is always fixed in money.
        """
        leverage_requested = min(signal_leverage, self.cfg.max_leverage)
        leverage_used = self.safe_leverage(entry_price, stop_loss_price, signal_leverage)

        risk_amount = account_balance * (self.cfg.risk_per_trade_pct / 100)
        price_distance = abs(entry_price - stop_loss_price)

        if price_distance <= 0:
            raise ValueError("Entry price equals the stop-loss: invalid signal")

        quantity = risk_amount / price_distance
        notional = quantity * entry_price
        margin_required = notional / leverage_used

        return SizingResult(
            quantity=quantity,
            margin_required=margin_required,
            leverage_used=leverage_used,
            leverage_requested=leverage_requested,
        )
