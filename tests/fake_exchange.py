"""An in-memory exchange with the ccxt methods the bot uses. It never touches the network.

Failures are scripted per method: fake.fail["create_order"] = [LOST_RESPONSE, None] means that
the first call fails after the exchange has accepted the order and the second one works.
ALWAYS as the last item repeats the failure before it forever.
"""
from types import SimpleNamespace

import ccxt

from exchange_client import ExchangeClient
from risk_manager import RiskManager
from signal_parser import TradeSignal
from trade_engine import TradeEngine

LOST_REQUEST = "lost request"      # the request never reached the exchange
LOST_RESPONSE = "lost response"    # the exchange did it, but the answer was lost
ALWAYS = "always"


class FakeClock:
    """Replaces the time module, so that waiting takes no real time."""
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeExchange:
    def __init__(self, price=100.0, limit_fill=1.0):
        self.price = price
        self.limit_fill = limit_fill    # share of a limit entry that fills at once
        self.orders = []                # accepted orders
        self.requests = []              # client IDs of all create_order calls, also failed ones
        self.position = 0.0             # signed: + long, - short
        self.balance = 1000.0
        self.slippage = 0.0             # real fill price minus the quoted one
        self.entry_price = 0.0          # average fill price of the position
        self.stop_loss = 0.0            # stop attached to the position, 0 = none
        self.stop_requests = []         # raw prices sent to move the stop
        self.fail = {}
        self.markets = {"X/USDT:USDT": {}}

    # ---- failure scripting
    def _next_failure(self, method):
        script = self.fail.get(method)
        if not script:
            return None
        if len(script) > 1 and script[1] == ALWAYS:
            return script[0]
        return script.pop(0)

    def _call(self, method, action):
        failure = self._next_failure(method)
        if failure is None:
            return action()
        if failure == LOST_REQUEST:
            raise ccxt.RequestTimeout("timeout")
        if failure == LOST_RESPONSE:
            action()
            raise ccxt.RequestTimeout("timeout")
        raise failure

    # ---- orders
    def create_order(self, symbol, type, side, amount, price=None, params=None):
        params = params or {}
        client_id = params.get("clientOrderId")
        self.requests.append(client_id)

        def accept():
            if client_id and any(o["clientOrderId"] == client_id for o in self.orders):
                raise ccxt.InvalidOrder('bybit {"retCode":110072,"retMsg":"OrderLinkedID is duplicate"}')
            reduce_only = bool(params.get("reduceOnly"))
            order = {"id": str(len(self.orders) + 1), "clientOrderId": client_id, "type": type,
                     "side": side, "amount": amount, "price": price, "reduceOnly": reduce_only,
                     "filled": 0.0, "status": "open"}
            self.orders.append(order)
            if type == "market":
                self._fill(order, amount)
            elif not reduce_only:
                self._fill(order, amount * self.limit_fill)
            return {"id": order["id"]}     # like Bybit: no status or filled size in the answer

        return self._call("create_order", accept)

    def _fill(self, order, quantity):
        if not order["reduceOnly"]:
            self.entry_price = self.price + self.slippage
        order["filled"] += quantity
        self.position += quantity if order["side"] == "buy" else -quantity
        if order["filled"] >= order["amount"] - 1e-9:
            order["status"] = "closed"

    def cancel_order(self, id, symbol, params=None):
        def action():
            wanted = (params or {}).get("orderLinkId")
            for o in self.orders:
                if (o["id"] == id or (wanted and o["clientOrderId"] == wanted)) and o["status"] == "open":
                    o["status"] = "canceled"
                    return
            raise ccxt.OrderNotFound("order not exists or too late to cancel")
        return self._call("cancel_order", action)

    def _find(self, params, is_open):
        wanted = (params or {}).get("orderLinkId")
        return [dict(o) for o in self.orders
                if o["clientOrderId"] == wanted and (o["status"] == "open") == is_open]

    def fetch_open_orders(self, symbol, params=None):
        return self._call("fetch_orders", lambda: self._find(params, True))

    def fetch_canceled_and_closed_orders(self, symbol, params=None):
        return self._call("fetch_orders", lambda: self._find(params, False))

    # ---- account and market data
    def fetch_positions(self, symbols=None):
        def action():
            if not self.position:
                return []
            return [{"symbol": "X/USDT:USDT", "contracts": abs(self.position),
                     "side": "long" if self.position > 0 else "short", "entryPrice": self.entry_price,
                     "info": {"stopLoss": str(self.stop_loss or "")}}]
        return self._call("fetch_positions", action)

    def fetch_ticker(self, symbol):
        return self._call("fetch_ticker",
                          lambda: {"bid": self.price, "ask": self.price, "last": self.price})

    def fetch_balance(self):
        return self._call("fetch_balance", lambda: {"USDT": {"free": self.balance}})

    def set_leverage(self, leverage, symbol):
        return self._call("set_leverage", lambda: None)

    def cancel_all_orders(self, symbol):
        def action():
            for o in self.orders:
                if o["status"] == "open":
                    o["status"] = "canceled"
        return self._call("cancel_all_orders", action)

    def price_to_precision(self, symbol, price):
        return f"{price:.2f}"

    def market(self, symbol):
        return {"id": symbol.split("/")[0] + "USDT"}

    def private_post_v5_position_trading_stop(self, params):
        def action():
            self.stop_requests.append(params["stopLoss"])
            self.stop_loss = float(params["stopLoss"])
        return self._call("private_post_v5_position_trading_stop", action)

    # ---- things that happen on the exchange without the bot
    def fill_take_profit(self, index):
        order = self.take_profits[index]
        self._fill(order, order["amount"])

    def close_position(self):
        """The stop-loss was hit. Reduce-only orders stay on the book."""
        self.position = 0.0

    def amount_to_precision(self, symbol, amount):
        return f"{int(amount * 1000 + 1e-9) / 1000:.3f}"

    # ---- shortcuts for assertions
    @property
    def entries(self):
        return [o for o in self.orders if not o["reduceOnly"]]

    @property
    def take_profits(self):
        return [o for o in self.orders if o["reduceOnly"]]


SIGNAL = TradeSignal("1", "XUSDT", "long", 99, 101, 5, 95, [105, 110])


def make_client(fake):
    client = ExchangeClient.__new__(ExchangeClient)    # skip __init__: it connects to Bybit
    client.exchange = fake
    return client


def make_config(**overrides):
    values = dict(
        dry_run=False, risk_per_trade_pct=1, max_concurrent_positions=3, max_leverage=5,
        max_daily_loss_pct=5, auto_close_on_opposite=True, move_to_breakeven_on_tp1=True,
        entry_zone_tolerance_pct=0.3, max_signal_age_sec=120, min_tp_legs=1,
        cancel_close_window_sec=600, tp_monitor_interval_sec=30, time_resync_interval_sec=600,
        entry_mode="market", entry_limit_timeout_sec=3)
    return SimpleNamespace(**{**values, **overrides})


def make_engine(fake, *args):
    cfg = make_config()
    return TradeEngine(cfg, RiskManager(cfg), make_client(fake), *args)
