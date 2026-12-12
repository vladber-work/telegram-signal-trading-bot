"""
Thin wrapper around ccxt for Bybit perpetual futures.

Important: the stop-loss/take-profit parameters of create_order can differ
slightly between ccxt versions. Before using it with real money, always verify
on testnet that the order really places the SL and TP: do not rely on the code
alone, check it with your own eyes in the exchange UI.
"""
import logging
import re
import time
import uuid

import ccxt

logger = logging.getLogger("exchange_client")

_free_balance_warned = False

# Bybit rejects a request whose timestamp is more than ~1 s ahead of the exchange clock,
# but tolerates lagging behind by up to recvWindow (10 s here). So the timestamp is shifted
# slightly BACK on purpose: a small drift of the local clock then does not cause error 10002.
TIME_SAFETY_MARGIN_MS = 1500

READ_ATTEMPTS = 3        # reads and other requests that are safe to repeat
SUBMIT_ATTEMPTS = 2      # order submissions, both with the same order ID
LOOKUP_ATTEMPTS = 3      # how many times to look for an order before giving up


class OrderStateUnknown(ccxt.BaseError):
    """The exchange did not confirm whether the order was accepted."""
    def __init__(self, message: str, client_id: str):
        super().__init__(message)
        self.client_id = client_id


def _is_ambiguous(error: ccxt.BaseError) -> bool:
    """True if the order may have been accepted despite the error (timeout, dropped
    connection, internal error of the exchange). A clear rejection is not ambiguous."""
    return isinstance(error, ccxt.OperationFailed) or "10016" in str(error)


# Possible lot multipliers of "cheap" coins on Bybit.
_LOT_MULTIPLIERS = (1000, 10000, 100000, 1000000, 10000000)
# 1 followed by at least three zeros at the start ('1000PEPE') or the end ('SHIB1000') of the name.
# Does not match real names such as '1INCH'.
_MULT_PREFIX = re.compile(r"^10{3,}(?=[A-Z])")
_MULT_SUFFIX = re.compile(r"(?<=[A-Z])10{3,}$")


class MarketData:
    """
    Public market data only: markets, prices, lot sizes. No API keys are used, and there are
    no methods that could place an order. This is all a dry run gets.

    Always mainnet: the signals are about mainnet prices, testnet ones differ.
    """
    exchange: ccxt.bybit

    def __init__(self):
        self.exchange = ccxt.bybit({"options": {"defaultType": "swap"}})
        self.exchange.load_markets()

    @staticmethod
    def _retry(request, *args, **kwargs):
        """Repeats a request after a network error. Only for requests that are safe to
        repeat (reads, set leverage, cancel). New orders go through _submit instead."""
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                return request(*args, **kwargs)
            except ccxt.NetworkError as e:
                if attempt == READ_ATTEMPTS:
                    raise
                logger.info("Network error (attempt %d of %d), retrying: %s", attempt, READ_ATTEMPTS, e)
                time.sleep(0.5 * attempt)

    def resolve_market(self, raw_symbol: str) -> tuple[str, int]:
        """
        Some coins with a very small price (SHIB, PEPE, FLOKI, BONK, MOG...)
        are traded on Bybit in lots of 1000 / 1,000,000 tokens. The multiplier can be
        at the start of the name ('1000PEPEUSDT', '1000000MOGUSDT') or at the end
        ('SHIB1000USDT'), so both variants are tried.

        Returns (correct_ccxt_symbol, multiplier).
        When talking to the exchange, prices (entry/target/stop-loss) must be MULTIPLIED
        by the multiplier and the token quantity DIVIDED by it.
        """
        if not raw_symbol.endswith("USDT"):
            raise ValueError(f"Unexpected ticker format: {raw_symbol}")
        base = raw_symbol[: -len("USDT")]

        naive = f"{base}/USDT:USDT"
        if naive in self.exchange.markets:
            return naive, 1

        tried = [naive]
        for mult in _LOT_MULTIPLIERS:
            for candidate_base in (f"{mult}{base}", f"{base}{mult}"):
                candidate = f"{candidate_base}/USDT:USDT"
                tried.append(candidate)
                if candidate in self.exchange.markets:
                    return candidate, mult

        # Check whether the exchange has anything similar: this shows whether the pair is not
        # listed at all or is named differently (then the problem is the name, not the listing).
        similar = sorted(m for m in self.exchange.markets if base in m.split("/")[0])[:5]
        if similar:
            hint = f"Similar markets on the exchange: {', '.join(similar)}."
        else:
            hint = (f"Nothing similar to '{base}' among {len(self.exchange.markets)} exchange "
                    f"markets: the pair is apparently not listed here.")

        raise ValueError(
            f"No Bybit market found under any of the variants: {', '.join(tried)}. {hint}"
        )

    def get_current_price(self, symbol: str) -> float:
        """Current price (last trade) for a symbol, used to check whether the price
        has left the entry zone by the time the signal is processed."""
        ticker = self._retry(self.exchange.fetch_ticker, symbol)
        return float(ticker["last"])

    def count_tp_legs(self, symbol: str, quantity: float, n_targets: int) -> int:
        """How many TP orders will fit into a position of the planned size BEFORE entry.
        The size is first rounded to the exchange step (as with a real order),
        then the number of targets is reduced until a share no longer rounds to zero.
        0 means a position of this size cannot be opened at all."""
        try:
            planned = float(self.exchange.amount_to_precision(symbol, quantity))
        except ccxt.BaseError:
            return 0
        if planned <= 0:
            return 0
        n = max(1, n_targets)
        while n > 1 and not self._leg_fits(symbol, planned / n):
            n -= 1
        return n

    def _leg_fits(self, symbol: str, qty: float) -> bool:
        """Whether the exchange accepts an order of this size (after rounding to the step)."""
        try:
            return float(self.exchange.amount_to_precision(symbol, qty)) > 0
        except ccxt.BaseError:
            return False


class ExchangeClient(MarketData):
    """Adds the account and orders. Needs API keys, never created in a dry run."""

    def __init__(self, api_key: str, api_secret: str, testnet: bool):
        self.exchange = ccxt.bybit({
            "apiKey": api_key,
            "secret": api_secret,
            "options": {
                "defaultType": "swap",  # perpetual futures
                # Bybit signs requests with a timestamp and rejects them when the
                # clocks are out of sync (ccxt.InvalidNonce). These two options
                # make ccxt compute the difference between the local clock and
                # the exchange server itself and account for it, instead of
                # relying on the accuracy of the system clock.
                "adjustForTimeDifference": True,
                "recvWindow": 10000,
            },
        })
        if testnet:
            self.exchange.set_sandbox_mode(True)
        # First get the clock difference (a public, unsigned request), and only then
        # load markets: load_markets() makes a SIGNED request, and if the local clock
        # runs more than a second ahead, Bybit answers InvalidNonce. The order used to be
        # reversed, and the bot could not start with even a small clock drift.
        for attempt in range(1, 4):
            try:
                self.exchange.load_time_difference()
                self.exchange.load_markets()
                break
            except ccxt.InvalidNonce as e:
                if attempt == 3:
                    raise
                logger.warning(
                    "Bybit rejected the request time (attempt %d of 3): %s. Recomputing "
                    "the clock difference and retrying. If it keeps happening, sync the "
                    "system clock.", attempt, e,
                )
                time.sleep(1)
        self.refresh_time_difference()

    def refresh_time_difference(self) -> None:
        """Recomputes the difference between the local clock and the exchange and shifts the
        request timestamp back by TIME_SAFETY_MARGIN_MS. Called at startup and then periodically:
        the system clock drifts over time, while ccxt computes the difference only once."""
        opts = self.exchange.options
        old = opts.get("timeDifference") or 0
        try:
            self.exchange.load_time_difference()
        except Exception as e:
            logger.warning("Could not recompute the clock difference with the exchange: %s", e)
            return
        opts["timeDifference"] = (opts.get("timeDifference") or 0) + TIME_SAFETY_MARGIN_MS
        new = opts["timeDifference"]
        if abs(new - old) > 500:
            logger.info("Clock offset updated: %d ms -> %d ms (local clock "
                        "relative to the exchange)", old, new)

    def ensure_isolated_margin(self, symbol: str) -> None:
        """
        Tries to switch the account to isolated margin mode.

        In the current Bybit system (Unified Trading Account) this is an
        ACCOUNT-WIDE setting, not a per-position one: by default Bybit
        uses Cross (REGULAR_MARGIN) unless it is changed. Our risk
        calculation (RiskManager.calculate_position_size) is truly reliable
        only with Isolated: the loss is physically limited to the margin of the
        specific position and cannot touch the rest of the account balance.

        The exact behavior may differ depending on the ccxt version and
        account type: ALWAYS verify manually in the exchange UI
        that the mode really is Isolated, do not rely only on
        this call.
        """
        try:
            self.exchange.set_margin_mode("isolated", symbol)
            logger.info("Margin mode switched to isolated (via %s)", symbol)
        except ccxt.BaseError as e:
            logger.warning(
                "Could not switch margin mode to isolated automatically (%s). "
                "Check and switch it manually in the exchange account settings, "
                "otherwise positions will be opened with Cross margin.", e,
            )

    def get_open_positions_info(self) -> list[dict]:
        """
        Returns the list of positions actually open on the exchange in a convenient form.

        Needed so that at startup the bot can reconcile its internal memory
        (empty on every start) with reality: otherwise after a restart
        (crash, OS update) the bot "forgets" the trades that are already
        open, and MAX_CONCURRENT_POSITIONS stops being accurate.
        """
        positions = self._retry(self.exchange.fetch_positions)
        result = []
        for p in positions:
            contracts = float(p.get("contracts") or 0)
            if contracts <= 0:
                continue
            ccxt_symbol = p["symbol"]
            base = ccxt_symbol.split("/")[0]
            # Strip the lot multiplier from the name (both '1000PEPE' and 'SHIB1000');
            # entry_price here is already in exchange terms, no extra multiplier needed.
            symbol_no_prefix = _MULT_SUFFIX.sub("", _MULT_PREFIX.sub("", base))
            result.append({
                "ccxt_symbol": ccxt_symbol,
                "symbol_no_usdt": symbol_no_prefix,
                "direction": "long" if p.get("side") == "long" else "short",
                "entry_price": float(p.get("entryPrice") or 0),
                "quantity": contracts,
            })
        return result

    def get_usdt_balance(self) -> float:
        global _free_balance_warned
        balance = self._retry(self.exchange.fetch_balance)
        usdt = balance.get("USDT") or {}
        free = usdt.get("free")
        if free is None:
            # On a Unified Trading Account the 'free' field comes back empty (None) rather
            # than missing, so 'total' is used. The warning is logged once per run,
            # otherwise the log fills up with the same line on every signal.
            free = usdt.get("total")
            if not _free_balance_warned:
                _free_balance_warned = True
                logger.warning(
                    "Bybit does not return a 'free' USDT balance (UTA), using 'total' everywhere. "
                    "This is expected, will not repeat. Currently: %s", free,
                )
        return float(free or 0)

    def set_leverage(self, symbol: str, leverage: int) -> None:
        """Raises if the leverage could not be set: with an unknown, higher leverage the
        liquidation price could be closer than the stop-loss, so the entry must not happen."""
        try:
            self._retry(self.exchange.set_leverage, leverage, symbol)
        except ccxt.BaseError as e:
            if "110043" in str(e) or "leverage not modified" in str(e):
                return  # leverage is already set to this value: not an error
            raise

    # ------------------------------------------------------------------ orders

    def _submit(self, symbol: str, type: str, side: str, amount: float,
                price: float | None = None, params: dict | None = None) -> str:
        """
        Sends an order and returns our own ID of it (orderLinkId on Bybit).

        A timeout does not tell whether the exchange got the order. So after an unclear
        error the order is looked up by its ID, and only if it is not there it is sent
        again WITH THE SAME ID: if the first request did arrive, Bybit rejects the second
        one as a duplicate. That makes the retry safe.

        A clear rejection (no balance, wrong size) is raised as is, without a retry.
        OrderStateUnknown means that even the lookups gave no answer.
        """
        client_id = f"bot-{uuid.uuid4().hex}"  # 36 characters, the maximum on Bybit
        unclear = False
        for attempt in range(1, SUBMIT_ATTEMPTS + 1):
            try:
                self.exchange.create_order(
                    symbol=symbol, type=type, side=side, amount=amount, price=price,
                    params={**(params or {}), "clientOrderId": client_id})
                return client_id
            except ccxt.BaseError as e:
                if not unclear and not _is_ambiguous(e):
                    raise
                unclear = True
                logger.warning("No clear answer for the %s %s order on %s (attempt %d of %d): %s",
                               type, side, symbol, attempt, SUBMIT_ATTEMPTS, e)
            if self._find_order(symbol, client_id):
                logger.info("The order on %s did reach the exchange, not sending it again", symbol)
                return client_id
        raise OrderStateUnknown(
            f"the exchange did not confirm the {type} {side} order on {symbol}: "
            f"check it in the Bybit app (order link ID {client_id})", client_id)

    def _find_order(self, symbol: str, client_id: str, attempts: int = LOOKUP_ATTEMPTS) -> dict | None:
        """Finds an order by our ID. None means "not found or no answer", so it must never
        be read as "not filled"."""
        params = {"orderLinkId": client_id}
        for attempt in range(attempts):
            if attempt:
                time.sleep(0.5)
            try:
                # Open orders first: an order that closes in between is then found in the history.
                for fetch in (self.exchange.fetch_open_orders,
                              self.exchange.fetch_canceled_and_closed_orders):
                    for order in fetch(symbol, params=params):
                        if order.get("clientOrderId") == client_id:
                            return order
            except ccxt.BaseError as e:
                logger.info("Could not look up the order on %s: %s", symbol, e)
        return None

    def _final_fill(self, symbol: str, client_id: str) -> float | None:
        """Filled size of an order that can no longer change. None if the order is still
        open or its state could not be determined."""
        for attempt in range(LOOKUP_ATTEMPTS):
            if attempt:
                time.sleep(0.5)
            order = self._find_order(symbol, client_id)
            if order and order["status"] != "open":
                return float(order.get("filled") or 0)
        return None

    def _cancel_and_get_fill(self, symbol: str, client_id: str) -> float | None:
        """Cancels an order and returns how much of it was filled. None if the exchange did
        not confirm that the order is closed: it may still fill later."""
        try:
            self._retry(self.exchange.cancel_order, None, symbol, params={"orderLinkId": client_id})
        except ccxt.BaseError as e:
            # Either it has already filled or the request failed: the order state tells which.
            logger.info("The entry order on %s was not cancelled: %s", symbol, e)
        return self._final_fill(symbol, client_id)

    def close_position_market(self, symbol: str, side: str, quantity: float) -> None:
        """
        Closes the position with a market order in the opposite direction.

        If the exchange has already closed the position by this moment (the
        stop-loss or a take-profit triggered before the opposite signal came), Bybit
        answers with a "position is zero" error. That is no reason to stop
        processing the signal: it is caught and processing continues as if there
        was nothing to close (which is true).
        """
        close_side = "sell" if side == "long" else "buy"
        try:
            self._submit(symbol, "market", close_side, quantity, params={"reduceOnly": True})
            logger.info("Closed position %s (%s), size %s", symbol, side, quantity)
        except ccxt.BaseError as e:
            if "position is zero" in str(e) or "110017" in str(e):
                logger.info(
                    "Position %s was already closed by the exchange before the opposite signal: "
                    "nothing to close, continuing to open the new trade", symbol,
                )
            else:
                raise

    def get_position_size(self, symbol: str) -> float | None:
        """Actual size of the open position for a symbol (in exchange units).
        0.0 means no position, None means it could not be determined (request error)."""
        try:
            for pos in self._retry(self.exchange.fetch_positions, [symbol]):
                contracts = float(pos.get("contracts") or 0)
                if contracts > 0:
                    return contracts
            return 0.0
        except Exception as e:
            logger.warning("Could not get the position size for %s: %s", symbol, e)
            return None

    def open_position_with_scaled_targets(
        self,
        symbol: str,
        direction: str,
        quantity: float,
        leverage: int,
        stop_loss: float,
        targets: list[float],
        entry_mode: str = "market",
        limit_timeout_sec: int = 10,
        zone: tuple[float, float] | None = None,
    ) -> dict:
        """
        Opens a position with a market order (or a limit order with a fallback, see entry_mode), sets a stop-loss for the whole position and
        splits the ACTUALLY filled size equally between the targets; each target
        is closed by a separate reduce-only limit order.

        Why "actually": a market order on a thin order book (especially on
        testnet) may fill only partially. If the TPs were laid out from the
        planned size, the last orders would not fit into the position and
        the exchange would reject them ("orderQty will be truncated to zero").

        Each TP order is placed independently: a failure of one does not cancel the others
        and does not lose the already open position (it is protected by the stop-loss).

        The filled size comes from the entry orders themselves. Raises if nothing was opened
        because of an error, or OrderStateUnknown if that could not be determined.
        """
        self.set_leverage(symbol, leverage)

        side = "buy" if direction == "long" else "sell"
        close_side = "sell" if direction == "long" else "buy"

        params = {"stopLoss": str(stop_loss)}
        filled: float | None
        try:
            if entry_mode == "limit":
                filled = self._enter_with_limit(symbol, side, quantity, params, limit_timeout_sec, zone)
            else:
                filled = self._final_fill(symbol, self._submit(symbol, "market", side, quantity, params=params))
        except OrderStateUnknown:
            if not self.get_position_size(symbol):
                raise
            filled = None  # the position is there, so the order did get through

        if filled is None:
            # The order state is not available: fall back to the position itself. It may
            # appear in the API with a small delay.
            filled = self.get_position_size(symbol)
            if filled == 0.0:
                time.sleep(0.7)
                filled = self.get_position_size(symbol)
        if filled is None:
            filled = quantity  # assume the plan: TPs are reduce-only, so they cannot open anything

        if filled <= 0:
            logger.error("The entry order for %s was not filled: not placing TPs", symbol)
            return {"tp_orders": [], "position_size": 0.0}
        total = min(filled, quantity)
        if total < quantity * 0.99:
            logger.warning("%s filled only %s of %s: laying out TPs from the actual size",
                           symbol, total, quantity)

        # How many TP orders fit into the position at all. Expensive contracts (BTC, ETH)
        # have a coarse minimum size step: with a 0.001 BTC position a quarter (0.00025)
        # rounds to zero and the exchange will not accept such an order. Then the number of
        # targets is reduced and the first N (nearest) are used, instead of failing after the entry has filled.
        n_legs = len(targets)
        while n_legs > 1 and not self._leg_fits(symbol, total / n_legs):
            n_legs -= 1
        if n_legs < len(targets):
            logger.warning(
                "Position %s (%s) is too small for %s TP orders because of the exchange's minimum "
                "size step: placing %s (the nearest targets), skipping the rest",
                symbol, total, len(targets), n_legs,
            )
        used_targets = targets[:n_legs]

        tp_orders = []
        allocated = 0.0
        for i, target_price in enumerate(used_targets):
            try:
                if i == len(used_targets) - 1:
                    # The last leg is the remainder (so the "tail" of the division is not lost);
                    # round() removes float noise such as 0.00999999 instead of 0.01,
                    # which would otherwise be truncated to zero.
                    leg_qty = float(self.exchange.amount_to_precision(
                        symbol, round(total - allocated, 10)))
                else:
                    leg_qty = float(self.exchange.amount_to_precision(symbol, total / n_legs))
            except ccxt.BaseError as e:
                logger.warning(
                    "TP%s for %s: could not round the size to the exchange step (%s), skipping",
                    i + 1, symbol, e,
                )
                continue
            allocated += leg_qty

            if leg_qty <= 0:
                continue

            try:
                tp_orders.append(self._submit(
                    symbol, "limit", close_side, leg_qty, target_price, {"reduceOnly": True}))
                logger.info("TP%s for %s: size=%s, price=%s", i + 1, symbol, leg_qty, target_price)
            except ccxt.BaseError as e:
                logger.warning(
                    "TP%s for %s was not placed (size=%s, price=%s): %s. Continuing with the "
                    "other targets, the position is protected by the stop-loss.",
                    i + 1, symbol, leg_qty, target_price, e,
                )

        if not tp_orders:
            logger.warning(
                "No TP orders were placed for %s: the position is protected only by the "
                "stop-loss. Place a take-profit manually in the exchange UI or close the position.",
                symbol,
            )

        logger.info(
            "Opened position %s %s, size=%s, leverage=%sx, SL=%s, targets placed=%s of %s",
            symbol, direction, total, leverage, stop_loss, len(tp_orders), len(targets),
        )
        return {"tp_orders": tp_orders, "position_size": total}

    def _enter_with_limit(
        self,
        symbol: str,
        side: str,
        quantity: float,
        params: dict,
        timeout_sec: int,
        zone: tuple[float, float] | None,
    ) -> float | None:
        """
        Entry with a limit order at the best price on our side of the book (bid for a long,
        ask for a short). If the order fills as a maker, the fee is noticeably lower than for a
        market order. Waits up to timeout_sec seconds for the fill. If the full size is not filled,
        the order is cancelled and the remainder is filled AT MARKET, but only if the price is still in the
        entry zone (zone = allowed bounds including tolerance); otherwise the remainder is skipped.
        The stop-loss is attached to the order and applies to the actually filled position.

        The remainder is bought only after the exchange has confirmed that the limit order is
        closed and how much of it was filled. Without that confirmation buying "the rest"
        could double the position.

        Returns the filled size, or None if it could not be determined.
        """
        try:
            ticker = self._retry(self.exchange.fetch_ticker, symbol)
            price = float(ticker["bid"] if side == "buy" else ticker["ask"])
            if price <= 0:
                raise ValueError("empty order book")
        except (ccxt.BaseError, KeyError, TypeError, ValueError) as e:
            logger.warning("Limit entry for %s not possible (no order book price: %s), entering at market",
                           symbol, e)
            return self._final_fill(symbol, self._submit(symbol, "market", side, quantity, params=params))

        try:
            client_id = self._submit(symbol, "limit", side, quantity, price, params)
        except OrderStateUnknown as e:
            self._cancel_and_get_fill(symbol, e.client_id)  # do not leave it on the book
            raise

        started = time.monotonic()
        filled: float | None = None
        while filled is None and time.monotonic() - started < timeout_sec:
            time.sleep(1.0)
            order = self._find_order(symbol, client_id, attempts=1)
            if order and order["status"] != "open":
                filled = float(order.get("filled") or 0)
        if filled is None:
            filled = self._cancel_and_get_fill(symbol, client_id)
        if filled is None:
            logger.error(
                "The limit entry order for %s could not be confirmed as closed: not buying the "
                "remainder. Check in the Bybit app that it is not left open (order link ID %s).",
                symbol, client_id)
            return None
        waited = time.monotonic() - started
        if filled >= quantity * 0.99:
            logger.info("Limit entry for %s filled in %.0f s (size %s at %s)", symbol, waited, filled, price)
            return filled

        try:
            remaining = float(self.exchange.amount_to_precision(symbol, round(quantity - filled, 10)))
        except ccxt.BaseError:
            remaining = 0.0
        if remaining <= 0:
            logger.info("Limit entry for %s: filled %s of %s, the remainder is too small: no fallback needed",
                        symbol, filled, quantity)
            return filled

        # From here on a part may already be filled, so errors must not escape: the filled
        # part still needs its take-profits.
        try:
            if zone is not None:
                now_price = self.get_current_price(symbol)
                if not (zone[0] <= now_price <= zone[1]):
                    logger.warning(
                        "Limit entry for %s: filled %s of %s in %.0f s, and the price %.8g is already outside "
                        "the entry zone %.8g-%.8g: not filling the remainder",
                        symbol, filled, quantity, waited, now_price, zone[0], zone[1])
                    return filled
            logger.info("Limit entry for %s: filled %s of %s in %.0f s, filling the remainder %s at market",
                        symbol, filled, quantity, waited, remaining)
            rest = self._final_fill(symbol, self._submit(symbol, "market", side, remaining, params=params))
        except OrderStateUnknown as e:
            logger.error("Limit entry for %s: %s", symbol, e)
            return None
        except ccxt.BaseError as e:
            if filled <= 0:
                raise
            logger.warning("Limit entry for %s: the remainder was not filled (%s), keeping %s",
                           symbol, e, filled)
            return filled
        return None if rest is None else filled + rest

    def cancel_all_open_orders(self, symbol: str) -> None:
        """Cancels the remaining (not yet triggered) TP orders for a symbol.
        Used when the position has fully closed (by stop, by all targets
        or because of an opposite signal), so that "orphaned" reduce-only
        orders are not left hanging."""
        try:
            self.exchange.cancel_all_orders(symbol)
            logger.info("Cancelled the remaining orders for %s", symbol)
        except ccxt.BaseError as e:
            logger.warning("Could not cancel orders for %s: %s", symbol, e)

    def move_stop_loss_to_breakeven(self, symbol: str, fallback_price: float, direction: str) -> bool:
        """
        Moves the stop-loss to the average fill price of the position, as the exchange reports
        it (fallback_price is used only if it does not), through the "raw" (implicit) ccxt
        method for the Bybit V5 endpoint POST /v5/position/trading-stop.

        The stop is only tightened and never loosened: if the position already
        has a stop better than breakeven (for example, set manually in profit),
        it is left as is.

        Fees are not included: an exit at this stop still costs the trading fees.

        Returns True if the stop is at breakeven or better (done), and False if
        it could not be moved; the bot will then retry on the next check.
        """
        try:
            positions = self._retry(self.exchange.fetch_positions, [symbol])
            position = next((p for p in positions if float(p.get("contracts") or 0) > 0), None)
            if position is None:
                logger.info("No open position for %s: no stop to move", symbol)
                return False

            entry_price = float(position.get("entryPrice") or fallback_price)
            # Rounded to the price step: the exchange may reject a price like 0.30000000000000004.
            target = self.exchange.price_to_precision(symbol, entry_price)

            info = position.get("info") or {}
            current = float(info.get("stopLoss") or position.get("stopLossPrice") or 0)
            if current > 0:
                already_there = current >= float(target) if direction == "long" else current <= float(target)
                if already_there:
                    logger.info("The stop for %s is already at breakeven or better (%s vs %s): leaving it",
                                symbol, current, target)
                    return True
            self.exchange.private_post_v5_position_trading_stop({
                "category": "linear",
                "symbol": self.exchange.market(symbol)["id"],
                "stopLoss": target,
                "positionIdx": 0,
            })
            logger.info("Stop-loss for %s moved to breakeven (%s)", symbol, target)
            return True
        except Exception as e:
            logger.warning(
                "Could not move the stop to breakeven for %s: %s. The position stays "
                "under the original stop-loss; the bot will retry when a take-profit "
                "fills on the exchange.", symbol, e,
            )
            return False
