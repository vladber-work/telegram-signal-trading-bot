# Telegram Signal Trading Bot

[![CI](https://github.com/vladber-work/telegram-signal-trading-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/vladber-work/telegram-signal-trading-bot/actions/workflows/ci.yml)

> [!WARNING]
> **Educational project. Not financial advice. Use at your own risk.**
> Trading leveraged crypto futures can lose more money than you expect, fast.
> This bot lost money in live trading (see [Results](#results)). Start with `DRY_RUN=true`
> and Bybit testnet, never give an API key withdrawal permissions, and only risk money you can afford to lose.

An asynchronous Python bot that reads trade signals from Telegram channels and executes them on
Bybit USDT perpetual futures with fixed-risk position sizing, an exchange-side stop-loss,
staged take-profits and automatic breakeven. It also includes an observe-only mode that records
signals from other sources, and a backtester that replays recorded signals on 1-minute candles.

Built with **Python 3, asyncio, Telethon, ccxt, SQLite, openpyxl, pytest**.

## Features

- **Telegram listener** (Telethon): listens to several chats/forum topics at once, can filter by
  message author, and handles edited messages.
- **Signal parsing**: regex parsers for two structured signal formats plus channel status updates
  (TP hit, stop hit, cancelled, opposite signal); a sanity check rejects signals whose stop or targets
  are on the wrong side of the entry.
- **Risk sizing**: position size is computed from the current price, so that the move to the stop-loss
  costs at most `RISK_PER_TRADE_PCT` of the balance, regardless of the leverage in the signal. Slippage
  and fees come on top. Leverage is capped so that the
  estimated liquidation price stays at least 1.3x farther than the stop (stop 5% -> max 13x).
- **Execution via ccxt**: market or limit entry (best bid/ask with a market fallback), stop-loss
  attached to the entry order, one reduce-only take-profit order per signal target, sized from the
  actually filled quantity, handling of lot multipliers (`1000PEPE`, `SHIB1000`) and coarse lot steps.
- **Safe retries**: every order carries its own ID. After a timeout the bot looks the order up by that ID
  and, if it is not found, sends it again with the same ID, which Bybit rejects if the first request did
  arrive. After a limit entry the remainder is bought at market only once the limit order is confirmed closed.
- **Position management**: after TP1 the stop moves to the average fill price (fees not included),
  based on the real position size on the exchange and not only on channel messages. The stop is never
  loosened. Also: reversal on an opposite signal, closing a freshly opened position if the channel
  cancels the signal.
- **Safety guards**: duplicate filter, entry-zone check, stale-signal check, max concurrent positions,
  daily loss limit, an attempt to switch the account to
  isolated margin (only a warning is logged if it fails), reconciliation with the exchange after
  restarts, clock-drift compensation for signed requests.
- **State that survives a restart** (SQLite): handled messages, so that a repeated or edited signal is not
  traded twice; the initial size and source of each position; the start-of-day balance for the daily loss
  limit. The exchange stays the source of truth for what is open. A dry run keeps its state in memory only.
- **Dry run on real prices**: checks signals against public Bybit prices and lot sizes without API keys.
  In this mode the bot gets a client that has no methods for placing orders.
- **Observe mode**: records signals from sources that are not traded (e.g. messages without a
  stop-loss) together with the Bybit price at that moment. On testnet these are testnet prices, so record
  signals for the backtester in a dry run or on mainnet.
- **Backtester**: replays recorded signals on Bybit 1-minute candles under several stop/target rule
  sets. Reports results in R (units of risk) before and after fees, win rate, profit factor and max
  drawdown, and can draw equity curves. Needs no API keys.
- **Reporting**: exports Bybit Closed P&L to an Excel workbook with formulas (per position, per close,
  per coin, per day).

## Architecture

```text
 Telegram chats / topics
          |
          v
 telegram_listener.py ---- source has mode=observe ----> observer.py ---> data/observe_journal.csv
   (Telethon, routing                                                            |
    by chat/topic/author)                                                        v
          |                                                                backtest.py
          v                                                     (Bybit 1-minute candles, public API)
 signal_parser.py  (signals + status updates)
          |
          v
 trade_engine.py  -- checks: duplicate, sanity, stale, entry zone, limits, reversal
          |      \
          |       risk_manager.py  (fixed-risk sizing, safe leverage)
          v
 exchange_client.py  (ccxt -> Bybit V5: entry, SL, TPs, breakeven, reconciliation)
          ^
          |  every 30 s: TP-fill monitor + clock resync (trade_engine.run_monitor)

 state.py     -> data/state_*.db           (handled signals, positions, start-of-day balance)
 journal.py   -> data/signals_journal.csv  (every signal and status update)
 report.py    -> statistics.xlsx           (Bybit Closed P&L, standalone)
```

| File | Responsibility |
|---|---|
| `main.py` | Entry point: loads config, connects to Bybit, starts the listener and the monitor |
| `config.py` | Settings from `.env`, signal sources |
| `telegram_listener.py` | Telethon client, routes messages to parsers by chat/topic/author |
| `signal_parser.py` | Parsers for new signals and channel status messages |
| `trade_engine.py` | Turns signals into actions, tracks positions, breakeven, reversals |
| `state.py` | SQLite storage for the state that must survive a restart |
| `risk_manager.py` | Position sizing and leverage limits |
| `exchange_client.py` | ccxt wrapper for Bybit: `MarketData` (public, read-only) and `ExchangeClient` (orders) |
| `observer.py` | Observe-only sources and their journal |
| `backtest.py` | Signal replay on 1-minute candles |
| `charts.py` | Equity curves and max drawdown (matplotlib) |
| `report.py` | Excel P&L report from Bybit Closed P&L |
| `get_chat_ids.py` | Helper that prints your chat and topic IDs |

## Installation

```bash
git clone https://github.com/vladber-work/telegram-signal-trading-bot.git
cd telegram-signal-trading-bot
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # Windows: copy .env.example .env
```

1. Get a Telegram `api_id` and `api_hash` at <https://my.telegram.org> (API development tools) and put
   them with your phone number into `.env`.
2. Run `python get_chat_ids.py` to find the chat ID (and topic ID for forum groups) of your signal
   channel, and set `TELEGRAM_CHANNEL_ID` / `TELEGRAM_TOPIC_ID`. On the first run Telethon asks for a
   login code and creates a `*.session` file. **This file gives full access to your Telegram account:
   keep it private** (it is git-ignored).
3. Create a Bybit API key with **Read + Trade** permissions only (no withdrawals).

## Running

The configuration ships in the safest mode: `DRY_RUN=true`, `BYBIT_TESTNET=true`. Settings are validated
at startup: a typo such as `DRY_RUN=ture` or an out-of-range number stops the bot with an error, and an empty
value means the default.

**1. Dry run** (public Bybit prices, no API keys, only logs what the bot would do):

```bash
python main.py
```

A dry run uses a made-up balance of 1000 USDT and does not simulate fills: a position disappears only when
the channel reports that it is closed. If Bybit is not reachable (it blocks some countries), the dry run
continues offline without the entry-zone and lot-size checks and says so in the log.

**2. Bybit testnet** (fake money): create a key on <https://testnet.bybit.com>, then in `.env`:

```ini
DRY_RUN=false
BYBIT_TESTNET=true
BYBIT_API_KEY=...
BYBIT_API_SECRET=...
```

Check in the exchange UI that the stop-loss and take-profit orders really appear, and that the
account margin mode is **Isolated**.

**3. Mainnet**: `BYBIT_TESTNET=false`, only after the steps above. Keep the risk per trade small.

On Windows, `scripts\run_bot.bat` restarts the bot automatically after a crash (e.g. a network drop).
Logs go to `logs/bot.log`, journals to `data/`.

### Backtester

```bash
python backtest.py --journal data/observe_journal.csv
python backtest.py --chart          # also draws equity curves (pip install -r requirements-dev.txt)
```

It downloads public 1-minute candles from Bybit, so no API keys are needed. Bybit blocks
requests from some countries (HTTP 403); the backtester cannot run there. `examples/sample_signals.csv`
documents the journal format and is used by the tests; its prices are synthetic, so running it against
real candles gives meaningless numbers. Use a journal recorded by the bot instead.

Known limits: only the journal of observe-only sources can be replayed, not the signals the bot traded;
the entry is always the market price at signal time; slippage is not modelled.

### Report

```bash
python report.py --since "2026-10-06 21:25"
```

### Tests

```bash
pip install -r requirements-dev.txt
pytest
ruff check .
mypy .
```

The tests cover settings validation, the signal parsers, position sizing and leverage limits, and the backtester
(including an end-to-end run with a fake public-data client, without network or API keys).
Order execution is tested against an in-memory exchange with lost requests, lost responses and failed
lookups. Restarts are simulated by starting a new engine on the same database.
The dry run was also checked by hand on live public Bybit prices with made-up signals: it sized a position
by the configured risk and skipped a signal whose entry zone the price had already left.

An earlier version of the bot traded live on Bybit (see [Results](#results)). The order execution was
rewritten after that: it is covered by tests with a simulated exchange, but has not been run against the
real Bybit API yet.

## Results

The bot traded a real Bybit account in October and November 2026. Live trading was stopped because it
lost money after fees. The numbers below come from the exchange's own Closed P&L export (`report.py`)
for **16 October to 6 November 2026**. They cover every position closed on the account in that period.
The raw export is private and is not published.

| Metric | Before fees | After fees |
|---|---|---|
| Closed positions | 281 | 281 |
| Win rate | 73.3% | 58.4% |
| Profit factor (gross profit / gross loss) | 0.98 | 0.75 |

![Running total of 281 closed positions as a share of all fees paid: it ends at -9% before fees and at -109% after fees](docs/results.png)

The chart shows the running total relative to all fees paid, because amounts of money are private. The
largest drop from a peak after fees was 124% of all fees paid in the period. The drawdown in percent of
the account is not given: it needs the account balance, which the export does not contain. The picture
is made with `python charts.py statistics.xlsx docs/results.png`.

### Backtest of two observed sources

Two more signal sources were only recorded, never traded. `backtest.py` replayed their signals from
28 October to 15 November 2026 on Bybit 1-minute candles. Results are after 0.2% fees per trade, in R
(units of risk per trade); a range covers all the stop/target rules tried.

| Source | Trades | Rules tried | Total | Profit factor |
|---|---|---|---|---|
| A | 42 | 6 | -8.8R to -3.1R | 0.48 to 0.86 |
| B | 9 | 3 | +0.5R to +8.1R | 1.19 to 2.57 |

Source A lost money under every rule. Source B looks profitable, but this rests on 4 winning trades out
of 9, which proves nothing. Another 4 of its signals were rejected because their targets were implausibly
far from the price.

### Lessons learned

- **Fees made up about 91% of the net loss.** Before fees the result was close to zero, slightly
  negative. Fees cost about 0.16% of the position size per round trip.
- **A high win rate is not an edge.** After fees 58% of positions were profitable, but the average
  winner was only 0.54 of the average loser.
- **Per-trade risk does not cap correlated risk.** On one of the five worst days, positions in five
  coins, all in the same direction, were closed at a loss within one hour.
- **Small samples prove little.** The best backtest result comes from the source with only 9 trades.

## Security notes

- `.env`, `*.session`, `data/` and `logs/` are git-ignored: they contain API keys, Telegram account
  access, real trades and channel messages.
- API keys need only Read + Trade permissions. Never enable withdrawals.
- Bybit's terms of service restrict access from some countries. Check that you are allowed to use it.

## License

[MIT](LICENSE) © 2026 Vladyslav Berezhnyi
