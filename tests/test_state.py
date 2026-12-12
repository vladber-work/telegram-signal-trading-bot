"""State that must survive a restart: handled signals, positions and the daily loss limit.

A restart is simulated by building a new engine on the same database file.
"""
import asyncio
import sqlite3
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fake_exchange import SIGNAL, FakeExchange, make_engine

import telegram_listener
import trade_engine
from config import Source
from signal_parser import TradeSignal
from state import StateStore

TEXT = "Signal ID: 1\n#XUSDT\nLong Entry Zone: 99-101\nLeverage: 5x\nStop-Loss: 95\nTarget 1: 105\nTarget 2: 110"


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "state.db")


def start_bot(fake, db):
    """A freshly started bot, as main.py does it."""
    engine = make_engine(fake, StateStore(db))
    engine.sync_with_exchange()
    return engine


def trade(engine, signal=SIGNAL, **kwargs):
    asyncio.run(engine.handle_new_signal(signal, "primary", **kwargs))


# ---------------------------------------------------------------- handled signals

def test_claim_rules():
    store = StateStore()
    assert store.claim_signal("chat:1", "key", now=1000, window=300) is True
    assert store.claim_signal("chat:1", "key", now=9000, window=300) is False    # same message, any time
    assert store.claim_signal("chat:2", "key", now=1200, window=300) is False    # same content, in the window
    assert store.claim_signal("chat:3", "key", now=9000, window=300) is True     # same content, much later
    assert store.claim_signal("chat:3", "edited", now=9001, window=300) is False # same message, new content
    assert store.claim_signal(None, "other", now=1000, window=300) is True       # no message ID
    assert store.claim_signal(None, "another", now=1000, window=300) is True


def test_released_signal_can_be_claimed_again():
    store = StateStore()
    store.claim_signal("chat:1", "key", now=1000, window=300)
    store.release_signal("key", since=700)
    assert store.claim_signal("chat:1", "key", now=1001, window=300) is True


def test_repeated_signal_is_ignored_after_a_restart(db, clock):
    fake = FakeExchange()
    trade(start_bot(fake, db))
    fake.close_position()                       # closed by the stop while the bot was down
    clock.sleep(120)
    trade(start_bot(fake, db))                  # the channel repeats the signal
    assert len(fake.entries) == 1 and fake.position == 0


# ---------------------------------------------------------------- old messages (real listener)

class Channel:
    """Delivers messages to the handlers that the real listener registers."""
    def __init__(self, engine):
        self.handlers = []
        engine.cfg.get_sources = lambda: [Source("primary", "primary", 1, None, "trade")]
        journal = SimpleNamespace(log_signal=lambda *a: None, log_status=lambda *a: None)
        telegram_listener.register_handlers(self, engine.cfg, engine, journal)

    def on(self, _event):
        return lambda handler: self.handlers.append(handler) or handler

    def _send(self, handler, posted, edited, message_id, text):
        def stamp(t):
            return datetime.fromtimestamp(t, timezone.utc) if t else None
        message = SimpleNamespace(raw_text=text, reply_to=None, id=message_id,
                                  date=stamp(posted), edit_date=stamp(edited))
        asyncio.run(handler(SimpleNamespace(chat_id=1, sender_id=1, message=message)))

    def post(self, posted, message_id=7, text=TEXT):
        self._send(self.handlers[0], posted, None, message_id, text)

    def edit(self, posted, edited, message_id=7, text=TEXT):
        self._send(self.handlers[1], posted, edited, message_id, text)


def test_edit_of_an_old_message_is_not_traded(clock):
    """Used to open a position: the time of the edit was taken as the time of the signal."""
    fake = FakeExchange()
    channel = Channel(make_engine(fake))
    channel.edit(posted=clock.now - 6 * 3600, edited=clock.now)
    assert fake.orders == []


def test_edit_of_a_handled_message_does_not_reopen_the_trade(db, clock):
    fake = FakeExchange()
    posted = clock.now
    Channel(start_bot(fake, db)).post(posted)
    assert len(fake.entries) == 1
    fake.close_position()
    clock.sleep(70)
    Channel(start_bot(fake, db)).edit(posted, clock.now, text=TEXT.replace("95", "94"))
    assert len(fake.entries) == 1


def test_signal_completed_by_a_quick_edit_is_traded(clock):
    """The channel sometimes posts a draft and fills in the details a moment later."""
    fake = FakeExchange()
    channel = Channel(make_engine(fake))
    posted = clock.now
    channel.post(posted, text="#XUSDT details soon")
    clock.sleep(20)
    channel.edit(posted, clock.now)
    assert len(fake.entries) == 1


# ---------------------------------------------------------------- positions

def test_take_profit_filled_while_the_bot_was_down_moves_the_stop(db, clock, monkeypatch):
    """Used to be lost: after a restart the already reduced size looked like the initial one."""
    fake = FakeExchange()
    trade(start_bot(fake, db))
    fake.fill_take_profit(0)
    clock.sleep(120)
    engine = start_bot(fake, db)
    moved = []
    monkeypatch.setattr(engine.exchange, "move_stop_loss_to_breakeven",
                        lambda symbol, price, direction: moved.append((symbol, price, direction)) or True)
    engine.check_tp_fills()
    assert [(m[0], m[2]) for m in moved] == [("X/USDT:USDT", "long")]

    restarted = start_bot(fake, db)             # breakeven is remembered as done
    assert restarted._open_positions["XUSDT"]["breakeven_done"] is True


def test_position_keeps_its_source_after_a_restart(db):
    fake = FakeExchange()
    trade(start_bot(fake, db))
    before = start_bot(fake, db)._open_positions["XUSDT"]
    assert before["source"] == "primary" and before["exchange_quantity"] == pytest.approx(2.0)


def test_position_closed_while_the_bot_was_down_is_removed(db, clock):
    fake = FakeExchange()
    trade(start_bot(fake, db))
    fake.close_position()
    clock.sleep(120)
    assert start_bot(fake, db)._open_positions == {}
    assert all(o["status"] != "open" for o in fake.take_profits)     # leftovers cancelled
    assert StateStore(db).load_positions() == {}


def test_exchange_wins_when_the_direction_differs(db):
    fake = FakeExchange()
    trade(start_bot(fake, db))
    fake.position = -3.0                        # reversed by hand while the bot was down
    position = start_bot(fake, db)._open_positions["XUSDT"]
    assert (position["direction"], position["exchange_quantity"]) == ("short", 3.0)
    assert position["source"] is None


def test_exchange_wins_when_the_position_has_grown(db):
    fake = FakeExchange()
    trade(start_bot(fake, db))
    fake.position = 5.0
    position = start_bot(fake, db)._open_positions["XUSDT"]
    assert position["exchange_quantity"] == 5.0 and position["source"] == "primary"


def test_failed_position_save_does_not_break_trading(monkeypatch):
    fake = FakeExchange()
    store = StateStore()
    engine = make_engine(fake, store)

    def broken(_positions):
        raise sqlite3.OperationalError("disk full")
    monkeypatch.setattr(store, "save_positions", broken)
    trade(engine)
    assert "XUSDT" in engine._open_positions


# ---------------------------------------------------------------- daily loss limit

def set_today(monkeypatch, day):
    monkeypatch.setattr(trade_engine, "date", SimpleNamespace(today=lambda: day))


def test_daily_loss_limit_survives_a_restart(db, monkeypatch):
    """Used to be reset: run_bot.bat restarts the bot and the loss counted from zero again."""
    set_today(monkeypatch, date(2026, 1, 5))
    fake = FakeExchange()
    start_bot(fake, db)
    fake.balance = 940.0                        # -6% with a 5% limit
    trade(start_bot(fake, db))
    assert fake.orders == []

    set_today(monkeypatch, date(2026, 1, 6))    # a new day starts from the new balance
    trade(start_bot(fake, db), TradeSignal("2", "XUSDT", "long", 99, 101, 5, 94, [105, 110]))
    assert len(fake.entries) == 1
