"""
This is where a signal turns into action: duplicate and risk-limit checks,
position sizing and the exchange call (or just a log line in DRY_RUN).
"""
import asyncio
import logging
import sqlite3
import time
from datetime import date

from config import Config
from exchange_client import ExchangeClient, MarketData
from risk_manager import RiskManager
from signal_parser import TradeSignal, to_ccxt_symbol, validate_signal
from state import StateStore

# Default multiplier when no exchange is connected (pure offline DRY_RUN)
# and there is nobody to ask for the real ticker name. In that case the
# calculation for coins like SHIB/PEPE/FLOKI is approximate: see the warning in the log.
_UNVERIFIED_MULTIPLIER = 1

logger = logging.getLogger("trade_engine")

RECONCILE_MIN_INTERVAL = 10   # sec: at most one reconciliation with the exchange per 10 seconds
NEW_POSITION_GRACE = 60       # sec: a just-opened position is not treated as "vanished"
BREAKEVEN_MAX_ATTEMPTS = 5     # attempts to move the stop to breakeven
DRY_RUN_BALANCE = 1000.0    # USDT, made up
DEDUP_WINDOW_SECONDS = 300  # ignore a repeat of the same signal within 5 minutes


class TradeEngine:
    def __init__(self, cfg: Config, risk_manager: RiskManager, exchange: ExchangeClient | None,
                 state: StateStore | None = None, market: MarketData | None = None):
        if cfg.dry_run and exchange:
            raise ValueError("A dry run must not get a client that can trade")
        self.cfg = cfg
        self.risk = risk_manager
        self.exchange = exchange          # account and orders; None in a dry run
        self.market = exchange or market  # prices and lot sizes; None if Bybit is not reachable

        self._last_reconcile: float = 0.0
        self._tp_monitor_failing: bool = False
        self._state = state or StateStore()      # in memory only, unless a file is given
        self._open_positions: dict[str, dict] = self._state.load_positions()   # by symbol

    def _save_positions(self) -> None:
        """Called after every change of _open_positions. An error is only logged: the order has
        already been sent by then, and after a restart the exchange is checked anyway."""
        try:
            self._state.save_positions(self._open_positions)
        except sqlite3.Error as e:
            logger.error("Could not save the positions to the state database: %s", e)

    def reconcile_positions(self) -> None:
        """
        Brings the bot's memory in line with the real positions on the exchange:
        - adds positions missing from memory (after a restart, manual trades);
        - corrects positions whose direction or size was changed on the exchange by someone else;
        - removes positions that no longer exist on the exchange: closed by the stop, TPs or
          LIQUIDATION. The channel never reports a liquidation, so without this check a
          "dead" position stays in memory, takes a MAX_CONCURRENT_POSITIONS slot
          and blocks new signals in the same direction.
        """
        if not self.exchange or self.cfg.dry_run:
            return

        try:
            real_positions = self.exchange.get_open_positions_info()
        except Exception as e:
            logger.warning(
                "Could not reconcile positions with the exchange (%s). The "
                "MAX_CONCURRENT_POSITIONS limit may be inaccurate until the next check.", e,
            )
            return

        now = time.time()
        self._last_reconcile = now
        real_symbols = set()

        for pos in real_positions:
            symbol = f"{pos['symbol_no_usdt']}USDT"
            real_symbols.add(symbol)
            known = self._open_positions.get(symbol)
            if known and known["direction"] == pos["direction"]:
                # A smaller size is normal (filled take-profits): the initial one is kept,
                # it is how the bot notices that TP1 has been reached.
                if pos["quantity"] > known["exchange_quantity"] * 1.001:   # not a rounding error
                    logger.warning("Position %s is larger on the exchange than expected: %.8g, not %.8g",
                                   symbol, pos["quantity"], known["exchange_quantity"])
                    known["exchange_quantity"] = pos["quantity"]
                continue
            self._open_positions[symbol] = {
                "direction": pos["direction"],
                "entry_price": pos["entry_price"],   # already in exchange terms
                "ccxt_symbol": pos["ccxt_symbol"],
                "multiplier": 1,                        # entry_price is already in exchange terms
                "exchange_quantity": pos["quantity"],
                "breakeven_done": False,                # unknown, defaults to "no"
                "opened_at": now,
                "source": None,                         # who opened it is unknown
            }
            logger.info(
                "Found an open position on the exchange that was not in the bot's memory: "
                "%s %s (exact SL/TP/targets unknown, only entry and size)",
                symbol, pos["direction"],
            )

        for symbol in list(self._open_positions):
            if symbol in real_symbols:
                continue
            pos = self._open_positions[symbol]
            if now - pos.get("opened_at", 0) < NEW_POSITION_GRACE:
                continue  # just opened: the exchange may not list it yet
            del self._open_positions[symbol]
            logger.info(
                "Position %s no longer exists on the exchange (closed by stop, TPs or "
                "liquidation): removing it from memory", symbol,
            )
            try:
                self.exchange.cancel_all_open_orders(pos["ccxt_symbol"])
            except Exception as e:
                logger.warning("Could not cancel the remaining orders for %s: %s", symbol, e)
        self._save_positions()

    def sync_with_exchange(self) -> None:
        """
        Called once at startup (only with a real exchange connected,
        not in DRY_RUN): picks up the already open positions and, on the first start of
        the day, records the balance as the base for the daily loss limit.
        """
        if not self.exchange or self.cfg.dry_run:
            return

        self.reconcile_positions()

        try:
            self._daily_pnl_pct(self.exchange.get_usdt_balance())
        except Exception as e:
            logger.warning("Could not record the day's starting balance: %s", e)

        logger.info(
            "Reconciliation with the exchange finished. Positions tracked: %d",
            len(self._open_positions),
        )

    def _is_duplicate(self, signal: TradeSignal, message_key: str | None) -> bool:
        """Also marks the signal as handled. Survives a restart (see StateStore.claim_signal)."""
        return not self._state.claim_signal(message_key, signal.dedup_key, time.time(), DEDUP_WINDOW_SECONDS)

    def _skip_until_repeated(self, signal: TradeSignal, error: Exception) -> None:
        """The exchange did not answer before any order was sent. The signal is forgotten by
        the duplicate filter, so that a repeat from the channel is handled as a new one."""
        self._state.release_signal(signal.dedup_key, time.time() - DEDUP_WINDOW_SECONDS)
        logger.error("Signal for %s not handled, no data from the exchange: %s. It will be "
                     "handled if the channel repeats it.", signal.symbol, error)

    def _daily_pnl_pct(self, current_balance: float) -> float:
        """Change of the balance since the start of the day, in percent. The starting balance is
        recorded on the first call of the day and kept in the state database, so a restart
        does not reset the daily loss limit."""
        start = self._state.start_balance(date.today().isoformat(), current_balance)
        if not start:
            return 0.0
        return (current_balance - start) / start * 100

    @staticmethod
    def _owned_by(position: dict, source: str | None) -> bool:
        """A position may be touched if it was opened by the same source. Positions found
        on the exchange at startup have no source (None), so any source may touch them."""
        owner = position.get("source")
        return source is None or owner is None or owner == source

    def _close_opposite_position(self, signal: TradeSignal, source: str | None) -> None:
        """If the coin has a position in the opposite direction, closes it at market
        (with AUTO_CLOSE_ON_OPPOSITE) and cancels its orders. Positions of other sources
        are left alone. The real size is taken from the exchange: after partial TPs it is smaller
        than the one stored in memory."""
        existing = self._open_positions.get(signal.symbol)
        if not existing or existing["direction"] == signal.direction:
            return
        if not self._owned_by(existing, source) or not self.cfg.auto_close_on_opposite:
            return
        logger.info("Closing the opposite position for %s before the new entry", signal.symbol)
        if self.exchange and not self.cfg.dry_run:
            ccxt_symbol = existing["ccxt_symbol"]
            size = self.exchange.get_position_size(ccxt_symbol)
            if size is None:
                size = existing["exchange_quantity"]
            try:
                if size > 0:
                    self.exchange.close_position_market(ccxt_symbol, existing["direction"], size)
                self.exchange.cancel_all_open_orders(ccxt_symbol)
            except Exception as e:
                logger.error(
                    "Could not close the opposite position for %s: %s. Close it manually in "
                    "the Bybit app.", signal.symbol, e,
                )
                return
        self._open_positions.pop(signal.symbol, None)
        self._save_positions()

    def observe_signal(self, signal: TradeSignal, source: str, message_key: str | None = None) -> None:
        """Observe mode: no trading, only parse and log the signal's
        metrics (what a channel is evaluated by later)."""
        if self._is_duplicate(signal, message_key):
            return
        reason = validate_signal(signal)
        if reason:
            logger.warning("[OBSERVE %s] %s: the signal looks invalid (%s), skipping",
                           source, signal.symbol, reason)
            return
        mid = signal.entry_mid
        stop_pct = abs(mid - signal.stop_loss) / mid * 100
        tp1_pct = abs(signal.targets[0] - mid) / mid * 100
        safe_lev = self.risk.safe_leverage(mid, signal.stop_loss, signal.leverage)
        logger.info(
            "[OBSERVE %s] %s %s: entry %.8g-%.8g, stop %.2f%% from entry, to TP1 %.2f%% "
            "(stop/TP1 = %.1f), targets %d, channel leverage %sx -> safe %sx. No orders placed.",
            source, signal.symbol, signal.direction, signal.entry_low, signal.entry_high,
            stop_pct, tp1_pct, stop_pct / tp1_pct if tp1_pct else 0, len(signal.targets),
            signal.leverage, safe_lev,
        )

    def _signal_is_stale(self, signal: TradeSignal, received_at: float | None) -> bool:
        """A signal older than MAX_SIGNAL_AGE_SEC is not traded. Protects against the case where
        the computer went to sleep (or the network dropped) and the bot processes the signal hours later:
        a market entry on a stale signal is no longer the same trade."""
        limit = self.cfg.max_signal_age_sec
        if not received_at or limit <= 0:
            return False
        age = time.time() - received_at
        if age > limit:
            logger.warning(
                "Signal for %s is stale: posted %.0f s ago (limit %d s), skipping "
                "so as not to enter at market on an old signal",
                signal.symbol, age, limit,
            )
            return True
        return False

    async def handle_new_signal(
        self, signal: TradeSignal, source: str = "primary", received_at: float | None = None,
        message_key: str | None = None,
    ) -> None:
        """received_at: when the message was first posted. message_key: "chat_id:message_id"."""
        if self._is_duplicate(signal, message_key):
            logger.info("Skipping a duplicate signal %s %s", signal.symbol, signal.direction)
            return

        logger.info(
            "New signal [%s]: %s %s, entry %.8g-%.8g, SL=%.8g, signal leverage=%sx",
            source, signal.symbol, signal.direction, signal.entry_low, signal.entry_high,
            signal.stop_loss, signal.leverage,
        )

        reason = validate_signal(signal)
        if reason:
            logger.warning("Signal for %s looks invalid (%s), skipping", signal.symbol, reason)
            return

        if self._signal_is_stale(signal, received_at):
            return

        # Before deciding, get a fresh picture from the exchange (liquidations, triggered stops),
        # at most once per RECONCILE_MIN_INTERVAL seconds.
        if self.exchange and not self.cfg.dry_run and \
                time.time() - self._last_reconcile > RECONCILE_MIN_INTERVAL:
            self.reconcile_positions()

        # Find the correct ticker on the exchange and the lot multiplier (see resolve_market).
        # Without market data (offline DRY_RUN) the multiplier cannot be
        # guessed: 1 is used with an explicit warning in the log.
        if self.market:
            try:
                ccxt_symbol, multiplier = self.market.resolve_market(signal.symbol)
            except ValueError as e:
                logger.error("Could not map ticker %s to the exchange: %s", signal.symbol, e)
                return
        else:
            ccxt_symbol = to_ccxt_symbol(signal.symbol)
            multiplier = _UNVERIFIED_MULTIPLIER
            logger.warning(
                "Exchange not connected: the lot multiplier for %s is not verified "
                "(assuming 1). For coins like SHIB/PEPE/FLOKI this may "
                "be wrong.", signal.symbol,
            )

        # Reversal: the channel changed direction on a coin where we hold a position the other
        # way. Closing the old position reduces risk, so it must NOT depend on the
        # position limit, the daily loss limit or the new signal's entry zone. This check used
        # to run after the limits: at 10/10 the signal was dropped entirely and the position
        # against the channel stayed open until its stop (two full stop-losses in live trading).
        self._close_opposite_position(signal, source)

        # Check whether the price has already left the stated entry zone:
        # without this the bot would buy/sell at market anyway, even if
        # the coin moved far from the intended range while the signal was processed.
        exchange_entry_low = signal.entry_low * multiplier
        exchange_entry_high = signal.entry_high * multiplier

        if self.market:
            try:
                current_price = self.market.get_current_price(ccxt_symbol)
            except Exception as e:
                self._skip_until_repeated(signal, e)
                return
            tol = self.cfg.entry_zone_tolerance_pct / 100
            allowed_low = exchange_entry_low * (1 - tol)
            allowed_high = exchange_entry_high * (1 + tol)
            if not (allowed_low <= current_price <= allowed_high):
                logger.warning(
                    "Price of %s is already outside the entry zone: price=%.8g, zone=%.8g-%.8g "
                    "(tolerance %.2g%%): signal skipped so as not to chase with a market order",
                    signal.symbol, current_price, exchange_entry_low, exchange_entry_high,
                    self.cfg.entry_zone_tolerance_pct,
                )
                return
            entry_price = current_price / multiplier     # in the units of the signal
            reason = validate_signal(signal, entry_price)
            if reason:
                logger.warning("Signal for %s skipped at the current price %.8g: %s",
                               signal.symbol, current_price, reason)
                return
        else:
            entry_price = signal.entry_mid
            logger.warning(
                "Exchange not connected: cannot check whether the entry zone for %s "
                "is still valid. Assuming it is.", signal.symbol,
            )

        # Get the balance. A dry run has no account, so it uses a made-up balance.
        if self.exchange:
            try:
                balance = self.exchange.get_usdt_balance()
            except Exception as e:
                self._skip_until_repeated(signal, e)
                return
        else:
            balance = DRY_RUN_BALANCE

        daily_pnl_pct = self._daily_pnl_pct(balance)
        logger.info(
            "Balance %.2f USDT (%+.2f%% since the start of the day), positions in memory: %d",
            balance, daily_pnl_pct, len(self._open_positions),
        )

        can_open, reason = self.risk.can_open_new_trade(len(self._open_positions), daily_pnl_pct)
        if not can_open:
            logger.warning("Signal for %s skipped: %s", signal.symbol, reason)
            return

        # Re-check freshness right before placing orders: the process may have "slept"
        # in the middle of processing (computer sleep), making the first check outdated.
        if self._signal_is_stale(signal, received_at):
            return

        # One position per coin. If ANOTHER source opened it, do not interfere:
        # otherwise a foreign signal would reverse the position and a foreign TP1 would move the stop.
        existing = self._open_positions.get(signal.symbol)
        if existing and not self._owned_by(existing, source):
            logger.info(
                "A position from source '%s' is already open for %s: ignoring the signal from source '%s'",
                signal.symbol, existing.get("source"), source,
            )
            return

        # _close_opposite_position has already run: if the position is still here, closing it
        # was not allowed or failed, so there is nothing to reverse.
        if existing and existing["direction"] != signal.direction:
            logger.warning("The opposite position for %s is still open: not entering", signal.symbol)
            return
        elif existing:
            logger.info("A position in the same direction already exists for %s: not opening a new one", signal.symbol)
            return

        # Size from the current price, so that the loss at the stop fits the risk budget. If the
        # price is closer to the stop than the middle of the zone, the middle is used: otherwise
        # the size would grow without limit as the price approaches the stop.
        worst_case = max if signal.direction == "long" else min
        sizing_price = worst_case(entry_price, signal.entry_mid)
        sizing = self.risk.calculate_position_size(
            account_balance=balance,
            entry_price=sizing_price,
            stop_loss_price=signal.stop_loss,
            signal_leverage=signal.leverage,
        )

        if sizing.leverage_used < sizing.leverage_requested:
            stop_pct = abs(sizing_price - signal.stop_loss) / sizing_price * 100
            logger.info(
                "Leverage for %s reduced %sx -> %sx: the stop is %.1f%% from entry, with higher "
                "leverage liquidation would come before the stop-loss",
                signal.symbol, sizing.leverage_requested, sizing.leverage_used, stop_pct,
            )

        first_target = signal.targets[0] if signal.targets else None
        if first_target is None:
            logger.warning("The signal for %s has no targets, skipping", signal.symbol)
            return

        # Convert the "raw" prices and quantity (computed in real token
        # units) to exchange terms: prices * multiplier, quantity / multiplier.
        # For coins without a multiplier (multiplier=1) this changes nothing.
        exchange_stop_loss = signal.stop_loss * multiplier
        exchange_targets = [t * multiplier for t in signal.targets]
        exchange_quantity = sizing.quantity / multiplier

        # Not enough room for TPs (coarse size step on BTC/ETH): the position would get
        # only one or two TPs while the stop is several times farther: a bad trade. Do not enter.
        if self.market and self.cfg.min_tp_legs > 1:
            need = min(self.cfg.min_tp_legs, len(exchange_targets))
            fits = self.market.count_tp_legs(ccxt_symbol, exchange_quantity, len(exchange_targets))
            if fits < need:
                logger.warning(
                    "Signal for %s skipped: with the exchange's minimum size step the position "
                    "(%.6g) fits %d TPs of %d, while MIN_TP_LEGS=%d",
                    signal.symbol, exchange_quantity, fits, len(exchange_targets),
                    self.cfg.min_tp_legs,
                )
                return

        if self.cfg.dry_run or not self.exchange:
            leg_qty = exchange_quantity / len(exchange_targets)
            targets_str = ", ".join(
                f"TP{i+1}={t:.8g} (size~{leg_qty:.6g})"
                for i, t in enumerate(exchange_targets)
            )
            logger.info(
                "[DRY_RUN] Would open %s (%s) %s at about %.8g: size=%.6g (in real tokens=%.6g), "
                "leverage=%sx, margin=%.2f USDT, SL=%.8g, lot multiplier=%s | %s",
                ccxt_symbol, signal.symbol, signal.direction, entry_price * multiplier,
                exchange_quantity, sizing.quantity,
                sizing.leverage_used, sizing.margin_required, exchange_stop_loss,
                multiplier, targets_str,
            )
        else:
            try:
                result = self.exchange.open_position_with_scaled_targets(
                    symbol=ccxt_symbol,
                    direction=signal.direction,
                    quantity=exchange_quantity,
                    leverage=sizing.leverage_used,
                    stop_loss=exchange_stop_loss,
                    targets=exchange_targets,
                    entry_mode=self.cfg.entry_mode,
                    limit_timeout_sec=self.cfg.entry_limit_timeout_sec,
                    zone=(
                        exchange_entry_low * (1 - self.cfg.entry_zone_tolerance_pct / 100),
                        exchange_entry_high * (1 + self.cfg.entry_zone_tolerance_pct / 100),
                    ),
                )
            except Exception as e:
                # The entry may or may not have filled before the error. Do not guess:
                # log briefly and reconcile memory with what is actually on the exchange.
                logger.error("Could not open a position for %s: %s", signal.symbol, e)
                self.reconcile_positions()
                return

            actual_size = result.get("position_size")
            if actual_size is not None and actual_size <= 0:
                self.reconcile_positions()
                return
            if actual_size:
                exchange_quantity = actual_size  # store the actual size, not the planned one

        self._open_positions[signal.symbol] = {
            "direction": signal.direction,
            # In real token units. Only a fallback for breakeven, which asks the exchange for the
            # real average fill price.
            "entry_price": entry_price,
            "ccxt_symbol": ccxt_symbol,
            "multiplier": multiplier,
            "exchange_quantity": exchange_quantity,     # in exchange units (lots)
            "breakeven_done": False,
            "opened_at": time.time(),
            "source": source,
        }
        self._save_positions()

    async def handle_position_closed(self, symbol_no_usdt: str, source: str | None = None) -> None:
        """
        Called on terminal channel messages: 'All targets achieved',
        'Closed at stoploss...', 'Stop Target Hit'. Used ONLY to clean up
        the remaining reduce-only TP orders (the exchange has already closed the position), so
        it is a housekeeping function, not a financial decision.
        """
        symbol = f"{symbol_no_usdt}USDT"
        position = self._open_positions.get(symbol)
        if not position:
            logger.info(
                "Channel reported a full close of %s, but the bot does not track this "
                "position (opened before the bot started or in another session): ignoring",
                symbol,
            )
            return

        if not self._owned_by(position, source):
            logger.info(
                "Source '%s' reported a close of %s, but the position was opened by source '%s': ignoring",
                source, symbol, position.get("source"),
            )
            return

        # A channel may say "closed" about its own trade while our position on the exchange
        # is still alive (different entry, different targets). The exchange is the source of truth:
        # while the position exists there, nothing is forgotten and the TP orders are left alone.
        if self.exchange and not self.cfg.dry_run:
            size = self.exchange.get_position_size(position["ccxt_symbol"])
            if size is None or size > 0:
                logger.info(
                    "Channel reported a close of %s, but on the exchange the position %s: "
                    "leaving it and its orders as they are (the exchange decides: stop/TPs)",
                    symbol, "is still open" if size else "could not be checked",
                )
                return

        self._open_positions.pop(symbol, None)
        self._save_positions()
        logger.info("Position %s fully closed: cancelling the remaining orders", symbol)

        if self.exchange and not self.cfg.dry_run:
            self.exchange.cancel_all_open_orders(position["ccxt_symbol"])

    async def handle_signal_cancelled(self, symbol_no_usdt: str, source: str | None = None) -> None:
        """
        The channel posted "#XXX/USDT Cancelled" (e.g. the target was reached before the price entered the zone):
        for the channel the signal no longer exists and it will not manage the trade (no TP1 etc.).
        If the bot entered on this signal very recently, the position is closed at
        market and its orders are cancelled. Old positions and positions found on the exchange at
        startup (unknown source) are left alone.
        """
        symbol = f"{symbol_no_usdt}USDT"
        position = self._open_positions.get(symbol)
        if not position:
            logger.info("Channel cancelled the signal for %s, the bot has no position for it: doing nothing", symbol)
            return

        window = self.cfg.cancel_close_window_sec
        if window <= 0:
            logger.info("Channel cancelled the signal for %s, but CANCEL_CLOSE_WINDOW_SEC=0: leaving the position", symbol)
            return

        if position.get("source") is None or position.get("source") != source:
            logger.info(
                "Channel cancelled the signal for %s, but the position was not opened by this source/by the bot in this "
                "session: leaving it", symbol,
            )
            return

        age = time.time() - position.get("opened_at", 0)
        if age > window:
            logger.info(
                "Channel cancelled the signal for %s, but the position was opened %.0f s ago (window %d s): "
                "not the same signal, leaving it", symbol, age, window,
            )
            return

        logger.warning(
            "Channel cancelled the signal for %s %.0f s after our entry: closing the position at market",
            symbol, age,
        )
        if self.exchange and not self.cfg.dry_run:
            ccxt_symbol = position["ccxt_symbol"]
            size = self.exchange.get_position_size(ccxt_symbol)
            if size is None:
                size = position["exchange_quantity"]
            if size > 0:
                try:
                    self.exchange.close_position_market(ccxt_symbol, position["direction"], size)
                except Exception as e:
                    logger.error(
                        "Could not close %s after the signal was cancelled: %s. Close the position manually "
                        "in the Bybit app.", symbol, e,
                    )
                    return
            self.exchange.cancel_all_open_orders(ccxt_symbol)
        self._open_positions.pop(symbol, None)
        self._save_positions()

    async def handle_tp1_hit(self, symbol_no_usdt: str, source: str | None = None) -> None:
        """symbol_no_usdt comes as 'BTC' (without /USDT) from the channel text."""
        symbol = f"{symbol_no_usdt}USDT"
        position = self._open_positions.get(symbol)
        if not position:
            logger.info(
                "Channel reported TP1 for %s, but the bot does not track this position "
                "(the signal was opened before the bot started or in another session): ignoring",
                symbol,
            )
            return

        if not self._owned_by(position, source):
            logger.info(
                "Source '%s' reported TP1 for %s, but the position was opened by source '%s': ignoring",
                source, symbol, position.get("source"),
            )
            return

        if not self.cfg.move_to_breakeven_on_tp1:
            return

        if position.get("breakeven_done"):
            return  # already moved: the channel sent a duplicate message

        # Channel status messages are tied only to the ticker: "Target 1" may refer to another,
        # earlier signal on the same coin. For positions opened by the bot, check on the
        # exchange that OUR take-profit actually filled (the size decreased). If not,
        # wait: the TP monitor will move the stop once our take-profit fills.
        if position.get("source") is not None and self.exchange and not self.cfg.dry_run:
            size = self.exchange.get_position_size(position["ccxt_symbol"])
            initial = position.get("exchange_quantity") or 0
            if size is not None and initial > 0 and size >= initial * 0.98:
                logger.info(
                    "Channel reported TP1 for %s, but our take-profit has not filled on the exchange yet "
                    "(size %.8g): waiting for our take-profit to fill before moving the stop. "
                    "The stop will be moved once it fills", symbol, size,
                )
                return

        logger.info("Target 1 reached for %s: moving the stop to breakeven", symbol)
        self._apply_breakeven(symbol, position)

    def _apply_breakeven(self, symbol: str, position: dict) -> None:
        """Moves the position's stop to its average fill price (the stop is never loosened:
        ExchangeClient checks that itself). Marks the position as "breakeven done"."""
        ccxt_symbol = position["ccxt_symbol"]
        exchange_entry_price = position["entry_price"] * position["multiplier"]

        if self.cfg.dry_run or not self.exchange:
            logger.info("[DRY_RUN] Would move the stop for %s to %.8g", symbol, exchange_entry_price)
            position["breakeven_done"] = True
        else:
            ok = self.exchange.move_stop_loss_to_breakeven(
                ccxt_symbol, exchange_entry_price, position["direction"]
            )
            # The flag is set on success. On failure the TP monitor retries
            # (every 30 s), but no more than BREAKEVEN_MAX_ATTEMPTS times, so the log is not flooded
            # if the price has already moved past the entry and the exchange rejects such a stop.
            attempts = position.get("breakeven_attempts", 0) + 1
            position["breakeven_attempts"] = attempts
            position["breakeven_done"] = bool(ok) or attempts >= BREAKEVEN_MAX_ATTEMPTS
            if not ok and attempts >= BREAKEVEN_MAX_ATTEMPTS:
                logger.warning(
                    "The stop for %s was not moved to breakeven after %d attempts: the position "
                    "stays under the original stop. It can be moved manually in the Bybit app.",
                    symbol, attempts,
                )
        self._save_positions()

    def check_tp_fills(self) -> None:
        """
        Breakeven based on the actual exchange state, not on the channel's words: if the position
        size is smaller than at entry, a take-profit (TP1) has filled, so the stop is moved to
        breakeven even if the channel did not send a "Target 1" message (or it came late).
        Without this, a missed message leaves the position under the full original stop and
        it can turn into a loss even though a take-profit was already taken.
        """
        if not self.exchange or self.cfg.dry_run or not self.cfg.move_to_breakeven_on_tp1:
            return
        pending = {s: p for s, p in self._open_positions.items() if not p.get("breakeven_done")}
        if not pending:
            return
        try:
            real = self.exchange.get_open_positions_info()
        except Exception as e:
            if not self._tp_monitor_failing:
                logger.warning("TP monitor: could not fetch positions from the exchange (%s)", e)
            self._tp_monitor_failing = True
            return
        self._tp_monitor_failing = False

        sizes = {f"{p['symbol_no_usdt']}USDT": p["quantity"] for p in real}
        for symbol, pos in pending.items():
            size = sizes.get(symbol)
            initial = pos.get("exchange_quantity") or 0
            if size is None or initial <= 0:
                continue
            if 0 < size < initial * 0.98:
                logger.info(
                    "Take-profit filled on the exchange for %s (size %.8g -> %.8g), no channel "
                    "TP1 message: moving the stop to breakeven", symbol, initial, size,
                )
                self._apply_breakeven(symbol, pos)

    async def run_monitor(self) -> None:
        """Background task: checks for take-profit fills every TP_MONITOR_INTERVAL_SEC seconds."""
        interval = self.cfg.tp_monitor_interval_sec
        if interval <= 0 or not self.exchange or self.cfg.dry_run:
            return
        logger.info("Take-profit monitor started (every %d s)", interval)
        resync = self.cfg.time_resync_interval_sec
        last_resync = time.monotonic()
        while True:
            await asyncio.sleep(interval)
            if resync > 0 and time.monotonic() - last_resync >= resync:
                last_resync = time.monotonic()
                try:
                    self.exchange.refresh_time_difference()
                except Exception as e:
                    logger.warning("Clock resync: unexpected error: %s", e)
            try:
                self.check_tp_fills()
            except Exception as e:
                logger.warning("TP monitor: unexpected error: %s", e)
