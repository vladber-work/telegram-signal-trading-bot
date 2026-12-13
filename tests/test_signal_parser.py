"""Tests for the Telegram message parsers. All messages are synthetic examples of the formats."""
from observer import parse_hashtag_signal, parse_plain_signal
from signal_parser import (
    TradeSignal,
    parse_new_signal,
    parse_new_signal_alt,
    parse_status_event,
    to_ccxt_symbol,
    validate_signal,
)

PRIMARY = """Signal ID: 12345
#SOLUSDT
Long Entry Zone: 120.5-121.5
Leverage: 20x
Stop-Loss: 115.0
Target 1: 122.4
Target 2: 123.6
Target 3: 125.4
Target 4: 128.5"""

ALT = """#SIGNAL (SOL/USDT)
Open LONG at price between $119.6 - $120.9 with X25 leverage.
Targets:
1) Close the order at the price $121.9
2) Close the order at the price $1,122.5
STOP LOSS: $115.6"""


def test_primary_signal_parsed():
    s = parse_new_signal(PRIMARY)
    assert s.signal_id == "12345"
    assert s.symbol == "SOLUSDT"
    assert s.direction == "long"
    assert (s.entry_low, s.entry_high) == (120.5, 121.5)
    assert s.entry_mid == 121.0
    assert s.leverage == 20
    assert s.stop_loss == 115.0
    assert s.targets == [122.4, 123.6, 125.4, 128.5]


def test_primary_signal_with_exponent_prices():
    text = PRIMARY.replace("120.5-121.5", "5.37e-06-5.39e-06").replace("Stop-Loss: 115.0", "Stop-Loss: 5.1e-06")
    s = parse_new_signal(text)
    assert s.entry_low == 5.37e-06 and s.stop_loss == 5.1e-06


def test_non_signal_message_ignored():
    assert parse_new_signal("Good morning, market looks calm today") is None
    assert parse_new_signal(PRIMARY.replace("Stop-Loss: 115.0", "")) is None


def test_duplicate_messages_share_dedup_key():
    assert parse_new_signal(PRIMARY).dedup_key == parse_new_signal(PRIMARY).dedup_key


def test_alt_format_with_thousands_separator():
    s = parse_new_signal_alt(ALT)
    assert s.symbol == "SOLUSDT" and s.direction == "long" and s.leverage == 25
    assert (s.entry_low, s.entry_high, s.stop_loss) == (119.6, 120.9, 115.6)
    assert s.targets == [121.9, 1122.5]


def test_status_events():
    tp = parse_status_event("#SOL/USDT Take-Profit target 1 ✅\nProfit: 32.5%\nPeriod: 2 Hours")
    assert (tp.kind, tp.symbol, tp.tp_number, tp.result_pct, tp.period) == ("tp", "SOL", 1, 32.5, "2 Hours")
    stop = parse_status_event("#ETH/USDT Closed at stoploss after reaching take profit\nLoss: 12.0%")
    assert (stop.kind, stop.result_pct) == ("closed_stoploss", -12.0)
    assert parse_status_event("#XRP/USDT Cancelled").kind == "cancelled"
    assert parse_status_event("#BTC/USDT Closed due to opposite direction signal").kind == "opposite"
    assert parse_status_event("random chat message") is None


def test_validate_signal():
    good = parse_new_signal(PRIMARY)
    assert validate_signal(good) is None
    bad_stop = TradeSignal("1", "SOLUSDT", "long", 120, 121, 20, 125.0, [130.0])
    assert "stop-loss must be below" in validate_signal(bad_stop)
    bad_targets = TradeSignal("1", "SOLUSDT", "short", 120, 121, 20, 125.0, [130.0])
    assert "targets must be below" in validate_signal(bad_targets)
    assert validate_signal(TradeSignal("1", "SOLUSDT", "long", 120, 121, 20, 115.0, [])) is not None


def test_to_ccxt_symbol():
    assert to_ccxt_symbol("BTCUSDT") == "BTC/USDT:USDT"


# The observed sources write in Russian, so the test messages are Russian too (all made up).
def test_hashtag_observe_format():
    s = parse_hashtag_signal("#XYZ/USDT\nSHORT\nПлечо: 3x-10x\nТп: 40%")
    assert s["symbol"] == "XYZUSDT" and s["direction"] == "short" and s["leverage"] == "3-10"
    assert s["note"] == "TP 40% (incl. leverage)"
    assert parse_hashtag_signal("Фиксируем частично") is None


def test_plain_observe_format():
    s = parse_plain_signal("XYZUSDT шорт\nВход 0.8090\nЦель 0.7225\n0.1% депозита 5x")
    assert s["symbol"] == "XYZUSDT" and s["direction"] == "short"
    assert s["entry"] == 0.809 and s["targets"] == [0.7225]
    assert s["size_pct"] == 0.1 and s["leverage"] == "5"
    lower_or_higher = parse_plain_signal("XYZUSDT лонг\nВход 0.0024 и ниже\nЦель 0.0026")
    assert lower_or_higher["direction"] == "long" and lower_or_higher["note"] == "entry 'or lower'"
    assert parse_plain_signal("закрыл, цель достигнута") is None
