"""Position size and breakeven must follow the real price, not the middle of the entry zone.

The signal used here: entry zone 99-101 (middle 100), stop 5 away. The risk budget is
1% of 1000 USDT = 10 USDT.
"""
import asyncio

import pytest
from fake_exchange import LOST_REQUEST, FakeExchange, make_engine

from signal_parser import TradeSignal

LONG = TradeSignal("1", "XUSDT", "long", 99, 101, 5, 95, [105, 110])
SHORT = TradeSignal("1", "XUSDT", "short", 99, 101, 5, 105, [95, 90])
STOP_REQUEST = "private_post_v5_position_trading_stop"


def trade(fake, signal):
    engine = make_engine(fake)
    asyncio.run(engine.handle_new_signal(signal, "primary"))
    return engine


# ---------------------------------------------------------------- position size

@pytest.mark.parametrize("signal, price", [(LONG, 101.0), (SHORT, 99.0)])
def test_loss_at_the_stop_stays_within_the_budget(signal, price):
    """Used to lose 12 USDT instead of 10 when the price was at the far edge of the zone."""
    fake = FakeExchange(price=price)
    trade(fake, signal)
    loss = abs(fake.position) * abs(price - signal.stop_loss)
    assert loss == pytest.approx(10.0, abs=0.01)


@pytest.mark.parametrize("signal, price", [(LONG, 99.0), (SHORT, 101.0)])
def test_better_price_does_not_increase_the_size(signal, price):
    """Closer to the stop the same budget would buy more; the size stays as for the middle."""
    fake = FakeExchange(price=price)
    trade(fake, signal)
    assert abs(fake.position) == pytest.approx(2.0)
    assert abs(fake.position) * abs(price - signal.stop_loss) < 10.0


def test_lot_multiplier_is_taken_into_account():
    """1000X contract: its price is 1000 times the price in the signal."""
    fake = FakeExchange(price=101.0)
    fake.markets = {"1000X/USDT:USDT": {}}
    trade(fake, TradeSignal("1", "XUSDT", "long", 0.099, 0.101, 5, 0.095, [0.105, 0.110]))
    assert fake.position * (101.0 - 95.0) == pytest.approx(10.0, abs=0.01)


@pytest.mark.parametrize("price, why", [(95.0, "at the stop"), (94.9, "beyond the stop"), (105.0, "at the target")])
def test_no_entry_when_the_price_makes_the_trade_pointless(price, why):
    fake = FakeExchange(price=price)
    trade(fake, TradeSignal("1", "XUSDT", "long", 94, 106, 5, 95, [105, 110]))
    assert fake.orders == [], why


# ---------------------------------------------------------------- breakeven

@pytest.mark.parametrize("signal, slippage", [(LONG, 0.4), (SHORT, -0.4)])
def test_breakeven_stop_is_the_real_fill_price(signal, slippage):
    """Used to be the middle of the zone (100), so a "breakeven" exit could be a loss."""
    fake = FakeExchange(price=100.5)
    fake.slippage = slippage
    engine = trade(fake, signal)
    fake.fill_take_profit(0)
    engine.check_tp_fills()
    assert fake.stop_loss == pytest.approx(100.5 + slippage)


def test_breakeven_price_is_rounded_to_the_tick():
    fake = FakeExchange(price=100.123456)
    engine = trade(fake, LONG)
    fake.fill_take_profit(0)
    engine.check_tp_fills()
    assert fake.stop_requests == ["100.12"]


def test_better_stop_is_never_loosened():
    fake = FakeExchange()
    engine = trade(fake, LONG)
    fake.fill_take_profit(0)
    fake.stop_loss = 103.0                       # moved into profit by hand
    engine.check_tp_fills()
    assert fake.stop_loss == 103.0 and fake.stop_requests == []
    assert engine._open_positions["XUSDT"]["breakeven_done"] is True


def test_failed_stop_move_is_retried():
    fake = FakeExchange()
    engine = trade(fake, LONG)
    fake.fill_take_profit(0)
    fake.fail[STOP_REQUEST] = [LOST_REQUEST]
    engine.check_tp_fills()
    assert engine._open_positions["XUSDT"]["breakeven_done"] is False
    engine.check_tp_fills()
    assert fake.stop_loss == pytest.approx(100.0)
    assert engine._open_positions["XUSDT"]["breakeven_done"] is True


def test_stop_is_not_moved_before_the_take_profit_fills():
    fake = FakeExchange()
    engine = trade(fake, LONG)
    engine.check_tp_fills()
    asyncio.run(engine.handle_tp1_hit("X", "primary"))   # the channel says so, our order says no
    assert fake.stop_requests == []
