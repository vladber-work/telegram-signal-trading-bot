"""
Replays recorded signals against real 1-minute Bybit candles.

Input is a signal journal in the format written by the bot's observer
(data/observe_journal.csv); examples/sample_signals.csv shows the format.
For each signal the entry is the Bybit price recorded at the moment of the
signal, and the trade is then simulated candle by candle under several rule
sets (stop, targets, move to breakeven). Results are measured in R, i.e. in
units of risk:
  +1R = made as much as was risked; -1R = a full stop-loss.
Fees are included: 0.2% of the position size per trade (entry + exit),
which is 0.2 / stop% in R.

If a single 1-minute candle touches both the stop and a target, the stop is
assumed to have been hit first (a conservative estimate).

Rule sets:
  * signals WITHOUT their own targets are tested with FIXED_RULES;
  * signals WITH their own target are tested with that target and each stop
    in OWN_TARGET_STOPS.

Known limitation: the entry is always the market price at signal time. A signal
that was meant to be entered with a far-away limit order is treated as filled
even if that limit order would never have been reached.

No API keys are needed: only public market data is downloaded.

Usage:
    python backtest.py --journal examples/sample_signals.csv
    python backtest.py                     # uses data/observe_journal.csv
    python backtest.py --chart             # also draws equity curves (needs matplotlib)
Output: backtest_report.txt (summary), backtest_trades.csv (one row per signal and
rule) and backtest_equity_N.png (with --chart, one per source) in the --out-dir
folder (default: data).

Times in the journal are UTC with an explicit offset. Times without an offset
(journals recorded by older versions) are read as local time of this computer.
"""
import argparse
import csv
import os
import sys
import time
from datetime import datetime, timedelta, timezone

from charts import equity_chart, max_drawdown

HOLD_HOURS = 48          # maximum holding time, then the position is closed at market
FEE_PCT = 0.2            # fee per trade, % of position size
DEDUP_MIN = 15           # the same signal (coin + direction) within 15 min is a duplicate

# Rules for signals without targets:
# (name, stop %, targets in % from entry, size fractions, breakeven after TP1)
FIXED_RULES: list[tuple[str, float, list[float], list[float], bool]] = [
    ("Stop 3%, targets 1.5/3/5/8%", 3, [1.5, 3, 5, 8], [.25, .25, .25, .25], True),
    ("Stop 5%, targets 2.5/5/8/12%", 5, [2.5, 5, 8, 12], [.25, .25, .25, .25], True),
    ("Stop 8%, targets 4/8/12/20%", 8, [4, 8, 12, 20], [.25, .25, .25, .25], True),
    ("Stop 5%, single target 5% (1:1)", 5, [5], [1.0], False),
    ("Stop 5%, single target 10% (1:2)", 5, [10], [1.0], False),
    ("Stop 10%, single target 10% (1:1)", 10, [10], [1.0], False),
]
# Rules for signals with their own target: that target, different stops
OWN_TARGET_STOPS = [5, 10, 20]


def load_signals(path):
    """Reads signal rows from a journal, skipping non-signals and duplicates."""
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    out: list[dict] = []
    last: dict[tuple, datetime] = {}
    for r in rows:
        if r["event"] != "signal" or not r["bybit_symbol"] or not r["bybit_price"]:
            continue
        # astimezone() reads a time without an offset as local time
        t = datetime.fromisoformat(r["time"]).astimezone(timezone.utc)
        key = (r["source"], r["symbol"], r["direction"])
        if key in last and (t - last[key]).total_seconds() < DEDUP_MIN * 60:
            continue
        last[key] = t
        r["ts"] = int(t.timestamp() * 1000)
        r["price"] = float(r["bybit_price"])
        out.append(r)
    return out


def fetch_candles(ex, symbol, since_ms, hours):
    """Downloads 1-minute candles [ts, open, high, low, close, volume] for `hours` hours."""
    end = min(since_ms + hours * 3600_000, ex.milliseconds())
    candles, cur = [], since_ms
    while cur < end:
        batch = ex.fetch_ohlcv(symbol, "1m", since=cur, limit=1000)
        if not batch:
            break
        candles += [c for c in batch if c[0] < end]
        nxt = batch[-1][0] + 60_000
        if nxt <= cur:
            break
        cur = nxt
    return candles


def simulate(direction, entry, sl_pct, tp_prices, fractions, breakeven, candles):
    """Returns (realized fraction, outcome, targets hit, max adverse move %, hours in trade, finished?)."""
    sgn = 1 if direction == "long" else -1
    stop = entry * (1 - sgn * sl_pct / 100)
    remaining, realized, hit, mae = 1.0, 0.0, 0, 0.0
    for i, (_ts, _open, high, low, *_) in enumerate(candles):
        adverse = (entry - low) / entry if sgn > 0 else (high - entry) / entry
        mae = max(mae, adverse * 100)
        stop_hit = (low <= stop) if sgn > 0 else (high >= stop)
        if stop_hit:
            realized += remaining * sgn * (stop - entry) / entry
            outcome = "stop" if hit == 0 else ("breakeven" if breakeven else "stop after target")
            return realized, outcome, hit, mae, i / 60, True
        while hit < len(tp_prices):
            tp = tp_prices[hit]
            if (high >= tp) if sgn > 0 else (low <= tp):
                realized += fractions[hit] * sgn * (tp - entry) / entry
                remaining -= fractions[hit]
                hit += 1
                if hit == 1 and breakeven:
                    stop = entry
            else:
                break
        if hit == len(tp_prices) or remaining <= 1e-9:
            return realized, "all targets", hit, mae, i / 60, True
    if not candles:
        return 0.0, "no candles", 0, 0.0, 0, False
    last = candles[-1][4]
    realized += remaining * sgn * (last - entry) / entry
    done = len(candles) >= HOLD_HOURS * 60 - 5
    return realized, ("closed on time limit" if done else "still open"), hit, mae, len(candles) / 60, done


def to_r(realized_frac, sl_pct):
    """Converts a realized price move (fraction) into R, net of fees."""
    return realized_frac * 100 / sl_pct - FEE_PCT / sl_pct


def rules_for(signal):
    """Rule sets for a signal: its own target if it has a usable one, otherwise FIXED_RULES.
    Returns (rules, skip_reason)."""
    entry, d = signal["price"], signal["direction"]
    sgn = 1 if d == "long" else -1
    if not signal.get("targets"):
        return [(name, sl, [entry * (1 + sgn * p / 100) for p in tps], fr, be)
                for name, sl, tps, fr, be in FIXED_RULES], ""
    try:
        tgt = float(signal["targets"].split(";")[0])
    except ValueError:
        return [], "the target is not a number"
    tgt *= float(signal.get("multiplier") or 1)
    move = sgn * (tgt - entry) / entry * 100
    if not (0.3 <= move <= 60):
        return [], f"target {tgt:g} is on the wrong side or too far from the price ({move:.1f}%)"
    return [(f"Own target, stop {sl}%", sl, [tgt], [1.0], False) for sl in OWN_TARGET_STOPS], ""


def evaluate_signal(signal, candles):
    """Simulates one signal under all its rule sets. Returns (trade rows, skip_reason)."""
    rules, reason = rules_for(signal)
    trades = []
    for name, sl, tp_prices, fr, be in rules:
        real, outcome, hit, mae, hours, done = simulate(
            signal["direction"], signal["price"], sl, tp_prices, fr, be, candles)
        trades.append({
            "time": signal["time"], "source": signal["source"], "symbol": signal["symbol"],
            "direction": signal["direction"], "rule": name, "entry": signal["price"],
            "R": round(to_r(real, sl), 3), "fee_R": round(FEE_PCT / sl, 3), "outcome": outcome, "targets_hit": hit,
            "max_drawdown_pct": round(mae, 2), "hours": round(hours, 1), "finished": done,
        })
    return trades, reason


def finished_by_rule(trades, source):
    """{rule: finished trades of the source, in the order they were closed}"""
    def closed_at(trade):
        opened = datetime.fromisoformat(trade["time"]).astimezone(timezone.utc)
        return opened + timedelta(hours=trade["hours"])
    rules: dict[str, list[dict]] = {}
    for t in sorted((t for t in trades if t["source"] == source and t["finished"]), key=closed_at):
        rules.setdefault(t["rule"], []).append(t)
    return rules


def draw_charts(trades, out_dir):
    """One picture per source. They are numbered: a source name may not be a valid file name."""
    for n, src in enumerate(dict.fromkeys(t["source"] for t in trades), 1):
        rules = finished_by_rule(trades, src)
        if rules:
            equity_chart(os.path.join(out_dir, f"backtest_equity_{n}.png"),
                         {rule: [t["R"] for t in st] for rule, st in rules.items()},
                         f"Backtest of '{src}', after fees", "Running total, R", "Closed trades")


def summarize(trades):
    """Builds the text summary per source and rule (finished trades only). The drawdown is
    the largest drop of the running total in R, with the trades in the order they were closed."""
    lines = [f"Signal backtest on Bybit 1-minute candles, {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC",
             f"Max holding time {HOLD_HOURS} h, fee {FEE_PCT}% per trade, results in R (units of risk).",
             f"Unfinished trades (signal younger than {HOLD_HOURS} h and still open) are excluded.", ""]
    for src in dict.fromkeys(t["source"] for t in trades):
        rules = finished_by_rule(trades, src)
        if not rules:
            continue
        lines.append(f"===== {src} =====")
        for rule, st in rules.items():
            rs = [t["R"] for t in st]
            fees = sum(t["fee_R"] for t in st)
            wins = [r for r in rs if r > 0]
            losses = [r for r in rs if r < 0]
            pf = sum(wins) / -sum(losses) if losses else float("inf")
            lines.append(f"{rule:40s} trades {len(rs):3d} | winners {len(wins):3d} ({len(wins)/len(rs)*100:3.0f}%) "
                         f"| before fees {sum(rs) + fees:+7.2f}R - fees {fees:5.2f}R = total {sum(rs):+7.2f}R "
                         f"| avg {sum(rs)/len(rs):+.3f}R | profit factor {pf:.2f} "
                         f"| max drawdown {max_drawdown(rs):5.2f}R")
        lines.append("")
    return lines


def main():
    parser = argparse.ArgumentParser(description="Replay recorded signals on Bybit 1-minute candles")
    parser.add_argument("--journal", default=os.path.join(os.getenv("DATA_DIR", "data"), "observe_journal.csv"),
                        help="signal journal CSV (default: data/observe_journal.csv)")
    parser.add_argument("--out-dir", default=os.getenv("DATA_DIR", "data"), help="where to write the results")
    parser.add_argument("--chart", action="store_true", help="also draw equity curves (needs matplotlib)")
    args = parser.parse_args()

    if not os.path.exists(args.journal):
        print("File not found:", args.journal)
        return
    import ccxt  # imported here so the pure functions above can be tested without it
    ex = ccxt.bybit({"enableRateLimit": True, "options": {"defaultType": "swap"}})
    try:
        ex.load_markets()
    except Exception as e:
        sys.exit(f"Bybit market data is not available (it is blocked in some countries): {str(e)[:200]}")
    signals = load_signals(args.journal)
    print(f"Signals to check: {len(signals)}")
    trades = []
    for n, s in enumerate(signals, 1):
        print(f"[{n}/{len(signals)}] {s['time']} {s['source']} {s['symbol']} {s['direction']}")
        try:
            candles = fetch_candles(ex, s["bybit_symbol"], s["ts"] + 60_000, HOLD_HOURS)
        except Exception as e:
            print("   could not download candles:", e)
            continue
        rows, reason = evaluate_signal(s, candles)
        if reason:
            print(f"   {reason}, skipping")
        trades += rows
        time.sleep(0.2)

    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "backtest_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(trades[0].keys()) if trades else ["empty"])
        w.writeheader()
        w.writerows(trades)
    lines = summarize(trades)
    with open(os.path.join(args.out_dir, "backtest_report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    if args.chart:
        draw_charts(trades, args.out_dir)


if __name__ == "__main__":
    main()
