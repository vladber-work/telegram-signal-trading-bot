"""Tests for the candle-based backtester. No network and no API keys are used."""
import csv
import os
import sys
import types
from datetime import datetime

import pytest

import backtest as bt

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "examples", "sample_signals.csv")


def candles(*bars):
    """bars: (high, low, close) tuples -> 1-minute candles."""
    return [[i * 60_000, close, high, low, close, 0] for i, (high, low, close) in enumerate(bars)]


def test_long_hits_target():
    real, outcome, hit, *_ , done = bt.simulate("long", 100, 5, [110], [1.0], False,
                                                  candles((104, 99, 103), (111, 102, 110)))
    assert (outcome, hit, done) == ("all targets", 1, True)
    assert real == pytest.approx(0.10)


def test_long_hits_stop():
    real, outcome, hit, mae, *_ = bt.simulate("long", 100, 5, [110], [1.0], False, candles((101, 94, 95)))
    assert (outcome, hit) == ("stop", 0)
    assert real == pytest.approx(-0.05)
    assert mae == pytest.approx(6.0)


def test_stop_counted_first_when_one_candle_touches_both():
    _, outcome, *_ = bt.simulate("long", 100, 5, [110], [1.0], False, candles((112, 94, 100)))
    assert outcome == "stop"


def test_breakeven_after_first_target():
    real, outcome, hit, *_ = bt.simulate("long", 100, 5, [102, 110], [.5, .5], True,
                                         candles((103, 99, 102), (102, 99.5, 100), (100, 98, 99)))
    assert (outcome, hit) == ("breakeven", 1)
    assert real == pytest.approx(0.01)       # half closed at +2%, the rest at entry


def test_short_hits_target():
    real, outcome, *_ = bt.simulate("short", 100, 5, [90], [1.0], False, candles((101, 89, 90)))
    assert outcome == "all targets" and real == pytest.approx(0.10)


def test_unfinished_trade_and_time_limit():
    *_, done = bt.simulate("long", 100, 5, [110], [1.0], False, candles((101, 99, 100)))
    assert done is False
    long_flat = candles(*[(100.5, 99.5, 100)] * (bt.HOLD_HOURS * 60))
    _, outcome, *_, done = bt.simulate("long", 100, 5, [110], [1.0], False, long_flat)
    assert (outcome, done) == ("closed on time limit", True)


def test_r_includes_fees():
    assert bt.to_r(-0.05, 5) == pytest.approx(-1.04)   # full stop at 5% plus 0.2% fees
    assert bt.to_r(0.10, 5) == pytest.approx(1.96)


def test_load_signals_skips_duplicates_messages_and_unlisted():
    sigs = bt.load_signals(SAMPLE)
    assert [s["symbol"] for s in sigs] == ["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"]
    assert sigs[0]["price"] == 1.0 and isinstance(sigs[0]["ts"], int)


def write_journal(path, *times):
    row = {"source": "s", "event": "signal", "direction": "long", "bybit_symbol": "X/USDT:USDT", "bybit_price": "1"}
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["time", "symbol", *row])
        w.writeheader()
        for n, t in enumerate(times):
            w.writerow({"time": t, "symbol": f"X{n}", **row})


def test_journal_time_does_not_depend_on_the_computer(tmp_path):
    """Used to be local time without an offset: on another computer wrong candles were loaded."""
    write_journal(tmp_path / "j.csv", "2026-01-05 10:00:00+00:00", "2026-01-05 12:00:00+02:00")
    assert [s["ts"] for s in bt.load_signals(tmp_path / "j.csv")] == [1767607200000, 1767607200000]


def test_old_journal_without_an_offset_is_local_time(tmp_path):
    write_journal(tmp_path / "j.csv", "2026-01-05 10:00:00", "2026-01-05 10:00:00+00:00")   # mixed is fine
    old, _new = bt.load_signals(tmp_path / "j.csv")
    assert old["ts"] == int(datetime(2026, 1, 5, 10).timestamp() * 1000)


def test_summary_shows_fees_and_drawdown():
    def trade(time, hours, r):
        return {"source": "s", "rule": "rule", "time": time, "hours": hours, "R": r, "fee_R": 0.04, "finished": True}
    # Closed in the order +2, -1, -1, +3: the drawdown is 2. In the order of opening it would be 1.
    trades = [trade("2026-01-05 10:00:00+00:00", 9, -1.0), trade("2026-01-05 11:00:00+00:00", 1, 2.0),
              trade("2026-01-05 12:00:00+00:00", 20, 3.0), trade("2026-01-05 13:00:00+00:00", 2, -1.0)]
    line = next(x for x in bt.summarize(trades) if x.startswith("rule"))
    assert "before fees   +3.16R - fees  0.16R = total   +3.00R" in line
    assert "max drawdown  2.00R" in line


def test_rule_selection():
    sigs = {s["symbol"]: s for s in bt.load_signals(SAMPLE)}
    rules, reason = bt.rules_for(sigs["AAAUSDT"])           # no own targets -> fixed rules
    assert len(rules) == len(bt.FIXED_RULES) and reason == ""
    rules, reason = bt.rules_for(sigs["CCCUSDT"])           # own target 10% away
    assert [r[1] for r in rules] == bt.OWN_TARGET_STOPS
    rules, reason = bt.rules_for(sigs["DDDUSDT"])           # target typo (90% away) -> rejected
    assert rules == [] and "too far" in reason


def test_evaluate_and_summarize():
    sig = {s["symbol"]: s for s in bt.load_signals(SAMPLE)}["CCCUSDT"]
    rows, _ = bt.evaluate_signal(sig, candles((0.56, 0.49, 0.55)))
    assert len(rows) == 3 and all(r["outcome"] == "all targets" for r in rows)
    text = "\n".join(bt.summarize(rows))
    assert "===== plain =====" in text and "Own target, stop 5%" in text


def test_main_runs_end_to_end_without_api_keys(tmp_path, monkeypatch):
    """Runs the full script with a fake public-data client instead of the real exchange."""
    class FakeBybit:
        def __init__(self, config):
            assert "apiKey" not in config and "secret" not in config   # public data only
        def load_markets(self):
            pass
        def milliseconds(self):
            return 1_900_000_000_000
        def fetch_ohlcv(self, symbol, timeframe, since, limit):
            assert timeframe == "1m"
            p = {"AAA/USDT:USDT": 1.0, "BBB/USDT:USDT": 2.0, "CCC/USDT:USDT": 0.5}.get(symbol, 0.8)
            return [[since + i * 60_000, p, p * 1.12, p * 0.995, p * 1.1, 0] for i in range(limit)]

    monkeypatch.setitem(sys.modules, "ccxt", types.SimpleNamespace(bybit=FakeBybit))
    monkeypatch.setattr(bt.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["backtest.py", "--journal", SAMPLE, "--out-dir", str(tmp_path), "--chart"])
    for k in ("BYBIT_API_KEY", "BYBIT_API_SECRET"):
        monkeypatch.delenv(k, raising=False)
    bt.main()
    report = (tmp_path / "backtest_report.txt").read_text(encoding="utf-8")
    assert "===== hashtag =====" in report and "===== plain =====" in report
    assert (tmp_path / "backtest_trades.csv").exists()
    assert [p.name for p in sorted(tmp_path.glob("*.png"))] == ["backtest_equity_1.png", "backtest_equity_2.png"]


def test_blocked_bybit_gives_a_clear_message(tmp_path, monkeypatch):
    def blocked():
        raise RuntimeError("403 Forbidden")
    monkeypatch.setitem(sys.modules, "ccxt", types.SimpleNamespace(
        bybit=lambda config: types.SimpleNamespace(load_markets=blocked)))
    monkeypatch.setattr(sys, "argv", ["backtest.py", "--journal", SAMPLE, "--out-dir", str(tmp_path)])
    with pytest.raises(SystemExit, match="blocked in some countries"):
        bt.main()
