# Project rules

Telegram signal trading bot (Python, asyncio, Telethon, ccxt) for Bybit perpetual futures.
This is a portfolio project: the goal is clean, tested engineering, not more profit.

## Safety

- Never run live trading and never use real API keys. Only the backtester, dry run or testnet.
- Before running any script, check in the code that it cannot send a real order.
- Never open, change or commit `.env`, `*.session` files or any keys. Variable names are in
  `.env.example`.
- Tests must not need network access or API keys: use a fake exchange.
- Do not push or rewrite git history without the owner's confirmation.

## Workflow

- One task = one finished change: code, passing tests, a separate commit. Then stop for review.
- Do not invent metrics or results. The README states only what the code or data confirms.
- Keep it simple: no new libraries or abstractions without a clear benefit.
- Code, comments, logs, commits and documentation are in English.

## Commands

```bash
pip install -r requirements-dev.txt
pytest                                                  # all tests
pytest tests/test_risk_manager.py                       # one file
ruff check .                                            # lint (--fix sorts imports)
mypy .                                                  # types
python backtest.py --journal data/observe_journal.csv   # public market data only, no keys
```
