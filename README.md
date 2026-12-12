# Telegram Signal Trading Bot

> [!WARNING]
> **Educational project. Not financial advice. Use at your own risk.**
> Trading leveraged crypto futures can lose more money than you expect, fast.
> This bot lost money in live trading (see [Results](#results)). Start with `DRY_RUN=true`
> and Bybit testnet, never give an API key withdrawal permissions, and only risk money you can afford to lose.

An asynchronous Python bot that reads trade signals from Telegram channels and executes them on
Bybit USDT perpetual futures with fixed-risk position sizing, an exchange-side stop-loss,
staged take-profits and automatic breakeven. It also includes an observe-only mode that records
signals from other sources, and a backtester that replays recorded signals on 1-minute candles.

Built with **Python 3, asyncio, Telethon, ccxt, openpyxl, pytest**.

## Features

- **Telegram listener** (Telethon): listens to several chats/forum topics at once, can filter by
  message author, and handles edited messages.
- **Signal parsing**: regex parsers for two structured signal formats plus channel status updates
  (TP hit, stop hit, cancelled, opposite signal); a sanity check rejects signals whose stop or targets
  are on the wrong side of the entry.
- **Risk sizing**: position size targets a loss of `RISK_PER_TRADE_PCT` of the balance at the stop-loss,
  regardless of the leverage in the signal. The size is computed from the middle of the entry zone, so
  the real loss differs with the actual fill price, slippage and fees. Leverage is capped so that the
  estimated liquidation price stays at least 1.3x farther than the stop (stop 5% -> max 13x).
- **Execution via ccxt**: market or limit entry (best bid/ask with a market fallback), stop-loss
  attached to the entry order, one reduce-only take-profit order per signal target, sized from the
  actually filled quantity, handling of lot multipliers (`1000PEPE`, `SHIB1000`) and coarse lot steps.
- **Position management**: breakeven after TP1 based on the real position size on the exchange
  (not only on channel messages), stop never loosened, reversal on an opposite signal, closing a
  freshly opened position if the channel cancels the signal.
- **Safety guards**: duplicate filter, entry-zone check, stale-signal check, max concurrent positions,
  daily loss limit (kept in memory, so a restart resets it), an attempt to switch the account to
  isolated margin (only a warning is logged if it fails), reconciliation with the exchange after
  restarts, clock-drift compensation for signed requests.
- **Observe mode**: records signals from sources that are not traded (e.g. messages without a
  stop-loss) together with the Bybit price at that moment.
- **Backtester**: replays recorded signals on Bybit 1-minute candles under several stop/target rule
  sets, results in R (units of risk), fees included. Needs no API keys.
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
| `risk_manager.py` | Position sizing and leverage limits |
| `exchange_client.py` | Thin ccxt wrapper for Bybit perpetual futures |
| `observer.py` | Observe-only sources and their journal |
| `backtest.py` | Signal replay on 1-minute candles |
| `report.py` | Excel P&L report from Bybit Closed P&L |
| `get_chat_ids.py` | Helper that prints your chat and topic IDs |

## Installation

```bash
# from the project folder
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

**1. Dry run** (no exchange connection, only logs what the bot would do):

```bash
python main.py
```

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
```

It downloads public 1-minute candles from Bybit, so no API keys are needed. `examples/sample_signals.csv`
documents the journal format and is used by the tests; its prices are synthetic, so running it against
real candles gives meaningless numbers. Use a journal recorded by the bot instead.

### Report

```bash
python report.py --since "2026-10-06 21:25"
```

### Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests cover settings validation, the signal parsers, position sizing and leverage limits, and the backtester
(including an end-to-end run with a fake public-data client, without network or API keys).
The trade engine, the exchange client and the Telegram listener are not covered yet.

## Results

> The figures below are the author's own summary of private trading records. The raw data is not
> published, so they cannot be reproduced from this repository.

The bot traded a real Bybit account (USDT perpetuals) for about one month, October to November 2026:

- **340+ live trades**, 24/7 on a home computer, with automatic restarts and reconciliation.
- **Net result: roughly break-even before fees, negative after fees.** Live trading was stopped after
  this evaluation. The risk per trade was lowered during the test.
- Two additional signal sources were recorded in observe mode and backtested on 1-minute candles
  before risking money on them: neither showed a reliable edge, so they were never traded.

### Lessons learned

- **Fees decided the outcome.** Over the whole period the trading fees were larger than the gross profit
  of the signals, which turned a slightly positive result into a loss. Limit (maker) entries helped, but
  only a third to two thirds of them filled before the price moved away (depending on the period).
- **Per-trade risk does not cap correlated risk.** The worst days came from several signals in the same
  direction hitting their stops within minutes of each other. Fixed risk per trade does not protect
  against a cluster of correlated positions.
- **Judge a signal source on data, not on screenshots.** One observed channel was negative under every tested
  exit rule (41 signals). Another (9 signals) looked profitable until reading the actual messages
  showed that its best trade was a limit order that never filled, which also exposed a limitation of this
  backtester: it assumes an entry at the market price when the signal appears.

## Security notes

- `.env`, `*.session`, `data/` and `logs/` are git-ignored: they contain API keys, Telegram account
  access, real trades and channel messages.
- API keys need only Read + Trade permissions. Never enable withdrawals.
- Bybit's terms of service restrict access from some countries. Check that you are allowed to use it.

## License

[MIT](LICENSE) © 2026 Vladyslav Berezhnyi
