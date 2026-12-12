"""Dry run: real public prices, but no way to send an order."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import ccxt
import pytest
from fake_exchange import (
    ALWAYS,
    LOST_REQUEST,
    SIGNAL,
    FakeExchange,
    make_client,
    make_config,
)

import backtest
import main
import telegram_listener
from config import Source
from exchange_client import ExchangeClient, MarketData
from risk_manager import RiskManager
from signal_parser import TradeSignal
from trade_engine import TradeEngine


class PublicOnlyExchange(FakeExchange):
    """Fails the test on any request that needs an account."""
    def _call(self, method, action):
        assert method == "fetch_ticker", f"{method} must not be called in a dry run"
        return super()._call(method, action)


def make_dry_engine(fake):
    cfg = make_config(dry_run=True)
    market = MarketData.__new__(MarketData)     # skip __init__: it connects to Bybit
    market.exchange = fake
    return TradeEngine(cfg, RiskManager(cfg), exchange=None, market=market)


def trade(engine, signal=SIGNAL):
    asyncio.run(engine.handle_new_signal(signal, "primary"))


# ---------------------------------------------------------------- no orders

def test_whole_life_of_a_position_sends_no_orders():
    fake = PublicOnlyExchange()
    engine = make_dry_engine(fake)
    engine.sync_with_exchange()
    trade(engine)
    assert engine._open_positions["XUSDT"]["direction"] == "long"
    asyncio.run(engine.handle_tp1_hit("X", "primary"))
    assert engine._open_positions["XUSDT"]["breakeven_done"] is True
    trade(engine, TradeSignal("2", "XUSDT", "short", 99, 101, 5, 105, [95, 90]))    # reversal
    assert engine._open_positions["XUSDT"]["direction"] == "short"
    asyncio.run(engine.handle_signal_cancelled("X", "primary"))
    assert engine._open_positions == {}
    trade(engine, TradeSignal("3", "XUSDT", "long", 99, 101, 5, 94, [105, 110]))
    asyncio.run(engine.handle_position_closed("X", "primary"))
    asyncio.run(engine.run_monitor())           # returns at once: nothing to monitor
    assert engine._open_positions == {}
    assert fake.orders == [] and fake.requests == []


def test_engine_refuses_a_trading_client_in_a_dry_run():
    cfg = make_config(dry_run=True)
    with pytest.raises(ValueError, match="dry run"):
        TradeEngine(cfg, RiskManager(cfg), make_client(FakeExchange()))


def test_market_data_has_no_trading_methods():
    trading = {n for n in vars(ExchangeClient) if not n.startswith("__")}
    assert {"_submit", "close_position_market", "set_leverage"} <= trading
    assert not [n for n in trading if hasattr(MarketData, n)]


def test_dry_run_never_uses_the_keys(monkeypatch):
    """Even if the keys are in .env, the dry run connects without them."""
    configs = []

    def fake_bybit(config):
        configs.append(config)
        return SimpleNamespace(load_markets=lambda: None)
    monkeypatch.setattr(ccxt, "bybit", fake_bybit)
    exchange, market = main.connect(make_config(dry_run=True, bybit_api_key="k", bybit_api_secret="s"))
    assert exchange is None and type(market) is MarketData
    assert len(configs) == 1 and "apiKey" not in configs[0] and "secret" not in configs[0]


# ---------------------------------------------------------------- real market checks

def test_signal_outside_the_entry_zone_is_skipped():
    """Used to be "traded": without market data the zone could not be checked."""
    engine = make_dry_engine(PublicOnlyExchange(price=120.0))
    trade(engine)
    assert engine._open_positions == {}


def test_unknown_market_is_skipped():
    fake = PublicOnlyExchange()
    fake.markets = {}
    engine = make_dry_engine(fake)
    trade(engine)
    assert engine._open_positions == {}


def test_lot_multiplier_comes_from_the_real_market():
    fake = PublicOnlyExchange(price=100.0)
    fake.markets = {"1000X/USDT:USDT": {}}
    engine = make_dry_engine(fake)
    trade(engine, TradeSignal("1", "XUSDT", "long", 0.099, 0.101, 5, 0.095, [0.105, 0.110]))
    position = engine._open_positions["XUSDT"]
    assert (position["ccxt_symbol"], position["multiplier"]) == ("1000X/USDT:USDT", 1000)
    assert position["exchange_quantity"] == pytest.approx(2.0)


def test_signal_waits_for_a_repeat_when_prices_are_unavailable():
    fake = PublicOnlyExchange()
    engine = make_dry_engine(fake)
    fake.fail["fetch_ticker"] = [LOST_REQUEST, ALWAYS]
    trade(engine)
    assert engine._open_positions == {}
    fake.fail.clear()
    trade(engine)
    assert "XUSDT" in engine._open_positions


# ---------------------------------------------------------------- Bybit not reachable

def test_works_offline_when_bybit_is_blocked(monkeypatch):
    """Bybit answers 403 in some countries: the dry run still starts, without market checks."""
    def blocked():
        raise ccxt.RateLimitExceeded("403 Forbidden")
    monkeypatch.setattr(ccxt, "bybit", lambda config: SimpleNamespace(load_markets=blocked))
    cfg = make_config(dry_run=True)
    exchange, market = main.connect(cfg)
    assert exchange is None and market is None
    engine = TradeEngine(cfg, RiskManager(cfg), exchange, market=market)
    trade(engine)
    assert "XUSDT" in engine._open_positions


# ---------------------------------------------------------------- observed signals

def test_observed_signals_get_a_price_and_can_be_backtested(tmp_path, monkeypatch):
    """Used to be recorded without a price in a dry run, so the backtester skipped them all."""
    monkeypatch.setattr(telegram_listener, "DATA_DIR", str(tmp_path))
    engine = make_dry_engine(PublicOnlyExchange(price=100.5))
    engine.cfg.get_sources = lambda: [Source("watched", "plain", 1, None, "observe", sender_id=5)]
    handlers = []
    client = SimpleNamespace(on=lambda _event: lambda h: handlers.append(h) or h)
    telegram_listener.register_handlers(client, engine.cfg, engine, SimpleNamespace())

    def post(sender_id, message_id):
        message = SimpleNamespace(raw_text="XUSDT лонг\nВход 100\nЦель 110", reply_to=None, id=message_id,
                                  date=datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc), edit_date=None)
        asyncio.run(handlers[0](SimpleNamespace(chat_id=1, sender_id=sender_id, message=message)))
    post(sender_id=6, message_id=1)             # another author: ignored
    post(sender_id=5, message_id=2)

    signals = backtest.load_signals(str(tmp_path / "observe_journal.csv"))
    assert [(s["source"], s["symbol"], s["price"]) for s in signals] == [("watched", "XUSDT", 100.5)]
    assert engine._open_positions == {}         # observed, not traded
