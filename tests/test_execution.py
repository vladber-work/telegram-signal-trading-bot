"""Order execution under network failures: one signal must never open more than the planned size.

Everything runs against FakeExchange: no network and no API keys.
"""
import asyncio
from types import SimpleNamespace

import ccxt
import pytest
from fake_exchange import ALWAYS, LOST_REQUEST, LOST_RESPONSE, FakeClock, FakeExchange

import exchange_client
from exchange_client import ExchangeClient
from risk_manager import RiskManager
from signal_parser import TradeSignal
from trade_engine import TradeEngine

SYMBOL = "X/USDT:USDT"
REJECTED = ccxt.InsufficientFunds("not enough balance")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    fake_clock = FakeClock()
    monkeypatch.setattr(exchange_client, "time", fake_clock)
    return fake_clock


def make_client(fake):
    client = ExchangeClient.__new__(ExchangeClient)    # skip __init__: it connects to Bybit
    client.exchange = fake
    return client


def open_long(fake, mode="market", quantity=1.0, targets=(105, 110), zone=(99, 101)):
    return make_client(fake).open_position_with_scaled_targets(
        symbol=SYMBOL, direction="long", quantity=quantity, leverage=5, stop_loss=95,
        targets=list(targets), entry_mode=mode, limit_timeout_sec=3, zone=zone)


def live_entry_size(fake):
    """Position plus what entry orders still on the book could add to it."""
    resting = sum(o["amount"] - o["filled"] for o in fake.entries if o["status"] == "open")
    return fake.position + resting


# ---------------------------------------------------------------- normal entries

@pytest.mark.parametrize("mode", ["market", "limit"])
def test_normal_entry(mode):
    fake = FakeExchange()
    result = open_long(fake, mode)
    assert fake.position == pytest.approx(1.0)
    assert result["position_size"] == pytest.approx(1.0)
    assert [(o["amount"], o["price"]) for o in fake.take_profits] == [(0.5, 105), (0.5, 110)]


def test_partial_limit_fill_is_completed_at_market():
    fake = FakeExchange(limit_fill=0.4)
    open_long(fake, "limit")
    assert [(o["type"], o["amount"]) for o in fake.entries] == [("limit", 1.0), ("market", 0.6)]
    assert live_entry_size(fake) == pytest.approx(1.0)


def test_remainder_skipped_when_price_left_the_zone():
    fake = FakeExchange(limit_fill=0.4)
    result = open_long(fake, "limit", zone=(90, 95))
    assert live_entry_size(fake) == pytest.approx(0.4)
    assert result["position_size"] == pytest.approx(0.4)
    assert sum(o["amount"] for o in fake.take_profits) == pytest.approx(0.4)


def test_every_order_has_its_own_id():
    fake = FakeExchange(limit_fill=0.4)
    open_long(fake, "limit")
    ids = [o["clientOrderId"] for o in fake.orders]
    assert len(ids) == 4 and all(ids) and len(set(ids)) == 4
    assert all(len(i) <= 36 for i in ids)     # Bybit limit


# ---------------------------------------------------------------- limit entry failures

def test_limit_filled_but_position_lookup_fails():
    """Used to buy the full size again at market: 2.0 instead of 1.0."""
    fake = FakeExchange()
    fake.fail["fetch_positions"] = [LOST_REQUEST, ALWAYS]
    open_long(fake, "limit")
    assert live_entry_size(fake) == pytest.approx(1.0)


def test_limit_cancel_never_confirmed():
    """Used to buy at market while the limit order was still on the book."""
    fake = FakeExchange(limit_fill=0.4)
    fake.fail["cancel_order"] = [LOST_REQUEST, ALWAYS]
    result = open_long(fake, "limit")
    assert live_entry_size(fake) <= 1.0 + 1e-9
    assert [o["type"] for o in fake.entries] == ["limit"]
    assert result["position_size"] == pytest.approx(0.4)


@pytest.mark.parametrize("failure", [LOST_REQUEST, LOST_RESPONSE])
def test_limit_cancel_fails_once(failure):
    fake = FakeExchange(limit_fill=0.4)
    fake.fail["cancel_order"] = [failure]
    open_long(fake, "limit")
    assert live_entry_size(fake) == pytest.approx(1.0)
    assert fake.position == pytest.approx(1.0)


def test_remainder_rejected_keeps_take_profits_for_the_filled_part():
    fake = FakeExchange(limit_fill=0.4)
    fake.fail["create_order"] = [None, REJECTED]
    result = open_long(fake, "limit")
    assert result["position_size"] == pytest.approx(0.4)
    assert sum(o["amount"] for o in fake.take_profits) == pytest.approx(0.4)


# ---------------------------------------------------------------- lost requests and responses

@pytest.mark.parametrize("mode", ["market", "limit"])
@pytest.mark.parametrize("failure", [LOST_REQUEST, LOST_RESPONSE])
def test_timeout_on_entry_opens_exactly_one_position(mode, failure):
    fake = FakeExchange()
    fake.fail["create_order"] = [failure]
    result = open_long(fake, mode)
    assert len(fake.entries) == 1
    assert fake.position == pytest.approx(1.0)
    assert result["position_size"] == pytest.approx(1.0)
    assert len(fake.take_profits) == 2


def test_resend_uses_the_same_id_so_the_exchange_can_reject_a_duplicate():
    """The order was accepted, but neither the answer nor the first lookups got through."""
    fake = FakeExchange()
    fake.fail["create_order"] = [LOST_RESPONSE]
    fake.fail["fetch_orders"] = [LOST_REQUEST] * 9
    open_long(fake)
    assert fake.requests[0] == fake.requests[1]
    assert fake.position == pytest.approx(1.0)


def test_total_outage_is_reported_as_unknown():
    fake = FakeExchange()
    fake.fail["create_order"] = [LOST_REQUEST, ALWAYS]
    fake.fail["fetch_orders"] = [LOST_REQUEST, ALWAYS]
    fake.fail["fetch_positions"] = [LOST_REQUEST, ALWAYS]
    with pytest.raises(exchange_client.OrderStateUnknown):
        open_long(fake)
    assert len(set(fake.requests)) == 1 and fake.position == 0


def test_rejected_entry_is_not_resent():
    fake = FakeExchange()
    fake.fail["create_order"] = [REJECTED]
    with pytest.raises(ccxt.InsufficientFunds):
        open_long(fake)
    assert len(fake.requests) == 1 and fake.orders == []


def test_take_profit_timeout_does_not_duplicate_it():
    fake = FakeExchange()
    fake.fail["create_order"] = [None, LOST_RESPONSE]
    open_long(fake)
    assert [o["price"] for o in fake.take_profits] == [105, 110]


def test_no_entry_when_leverage_cannot_be_set():
    """Trading with an unknown leverage could put liquidation before the stop-loss."""
    fake = FakeExchange()
    fake.fail["set_leverage"] = [ccxt.BadRequest("leverage invalid")]
    with pytest.raises(ccxt.BadRequest):
        open_long(fake)
    assert fake.orders == []


def test_leverage_already_set_is_not_an_error():
    fake = FakeExchange()
    fake.fail["set_leverage"] = [ccxt.BadRequest('{"retCode":110043,"retMsg":"leverage not modified"}')]
    open_long(fake)
    assert fake.position == pytest.approx(1.0)


def test_closing_an_already_closed_position_is_fine():
    fake = FakeExchange()
    fake.fail["create_order"] = [ccxt.InvalidOrder('{"retCode":110017,"retMsg":"position is zero"}')]
    make_client(fake).close_position_market(SYMBOL, "long", 1.0)


def test_close_timeout_closes_once():
    fake = FakeExchange()
    open_long(fake)
    fake.fail["create_order"] = [LOST_RESPONSE]
    make_client(fake).close_position_market(SYMBOL, "long", 1.0)
    assert fake.position == pytest.approx(0.0)


# ---------------------------------------------------------------- real ccxt, offline

@pytest.fixture
def bybit():
    client = ccxt.bybit()
    client.set_markets([client.safe_market_structure({
        "id": "XUSDT", "symbol": SYMBOL, "base": "X", "quote": "USDT", "settle": "USDT", "type": "swap",
        "swap": True, "spot": False, "option": False, "contract": True, "linear": True, "inverse": False,
        "precision": {"amount": 0.001, "price": 0.01}})])
    return client


def test_ccxt_sends_our_id_as_order_link_id(bybit):
    """Guards the contract with ccxt: without orderLinkId the duplicate protection is gone."""
    request = bybit.create_order_request(SYMBOL, "market", "buy", 1.0, None,
                                         {"clientOrderId": "my-id", "stopLoss": "95"}, True)
    assert request["orderLinkId"] == "my-id"
    assert request["stopLoss"] == "95"
    cancel = bybit.cancel_order_request(None, SYMBOL, {"orderLinkId": "my-id"})
    assert cancel["orderLinkId"] == "my-id" and "orderId" not in cancel


def test_order_lookup_through_ccxt(bybit, monkeypatch):
    """The order is not among the open ones, so it must be found in the order history."""
    queries = []

    def answer(orders):
        def request(params):
            queries.append(params)
            return {"result": {"list": orders}}
        return request

    other = {"symbol": "XUSDT", "orderId": "1", "orderLinkId": "other", "orderStatus": "Filled",
             "side": "Buy", "orderType": "Limit", "qty": "1", "cumExecQty": "1"}
    ours = {**other, "orderId": "2", "orderLinkId": "my-id", "orderStatus": "PartiallyFilledCanceled",
            "cumExecQty": "0.4"}
    monkeypatch.setattr(bybit, "privateGetV5OrderRealtime", answer([other]))
    monkeypatch.setattr(bybit, "privateGetV5OrderHistory", answer([ours]))
    assert make_client(bybit)._final_fill(SYMBOL, "my-id") == pytest.approx(0.4)
    assert [q["orderLinkId"] for q in queries] == ["my-id", "my-id"]


# ---------------------------------------------------------------- engine

SIGNAL = TradeSignal("1", "XUSDT", "long", 99, 101, 5, 95, [105, 110])


def make_engine(fake):
    cfg = SimpleNamespace(
        dry_run=False, risk_per_trade_pct=1, max_concurrent_positions=3, max_leverage=5,
        max_daily_loss_pct=5, auto_close_on_opposite=True, move_to_breakeven_on_tp1=True,
        entry_zone_tolerance_pct=0.3, max_signal_age_sec=120, min_tp_legs=1,
        entry_mode="market", entry_limit_timeout_sec=3)
    return TradeEngine(cfg, RiskManager(cfg), make_client(fake))


@pytest.mark.parametrize("method", ["fetch_ticker", "fetch_balance"])
def test_short_network_failure_does_not_lose_the_signal(method):
    fake = FakeExchange()
    fake.fail[method] = [LOST_REQUEST]
    asyncio.run(make_engine(fake).handle_new_signal(SIGNAL))
    assert fake.position == pytest.approx(2.0)      # 1% of 1000 USDT, 5 USDT to the stop


@pytest.mark.parametrize("method", ["fetch_ticker", "fetch_balance"])
def test_repeated_signal_is_traded_after_an_outage(method):
    fake = FakeExchange()
    engine = make_engine(fake)
    fake.fail[method] = [LOST_REQUEST, ALWAYS]
    asyncio.run(engine.handle_new_signal(SIGNAL))
    assert fake.orders == []
    fake.fail.clear()
    asyncio.run(engine.handle_new_signal(SIGNAL))
    assert fake.position == pytest.approx(2.0)
    asyncio.run(engine.handle_new_signal(SIGNAL))   # now it is a real duplicate
    assert fake.position == pytest.approx(2.0)


def test_no_reversal_while_the_old_position_cannot_be_closed():
    fake = FakeExchange()
    engine = make_engine(fake)
    asyncio.run(engine.handle_new_signal(SIGNAL))
    orders_before = len(fake.orders)
    fake.fail["create_order"] = [REJECTED, ALWAYS]
    short = TradeSignal("2", "XUSDT", "short", 99, 101, 5, 105, [95, 90])
    asyncio.run(engine.handle_new_signal(short))
    assert len(fake.orders) == orders_before and fake.position == pytest.approx(2.0)
    assert engine._open_positions["XUSDT"]["direction"] == "long"
