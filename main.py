import asyncio
import logging
import os
import sys

from config import DATA_DIR, LOG_DIR, ConfigError, load_config
from exchange_client import ExchangeClient
from journal import SignalJournal
from risk_manager import RiskManager
from state import StateStore
from telegram_listener import run
from trade_engine import TradeEngine

os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.path.join(LOG_DIR, "bot.log"), encoding="utf-8"),
    ],
)

logger = logging.getLogger("main")


async def main() -> None:
    cfg = load_config()

    logger.info(
        "Starting. DRY_RUN=%s, TESTNET=%s, MAX_LEVERAGE=%sx, RISK_PER_TRADE=%s%%",
        cfg.dry_run, cfg.bybit_testnet, cfg.max_leverage, cfg.risk_per_trade_pct,
    )

    exchange = None
    if not cfg.dry_run:
        exchange = ExchangeClient(cfg.bybit_api_key, cfg.bybit_api_secret, cfg.bybit_testnet)
        balance = exchange.get_usdt_balance()
        logger.info("Connected to Bybit. USDT balance: %.2f", balance)
        # On a Bybit UTA account the margin mode is account-wide, so it is switched once at startup.
        exchange.ensure_isolated_margin("BTC/USDT:USDT")
    else:
        logger.info("DRY_RUN is on: not connecting to the exchange, only logging actions.")

    risk_manager = RiskManager(cfg)
    # A dry run has no real positions to remember. Testnet and mainnet must never share state.
    state_file = "state_testnet.db" if cfg.bybit_testnet else "state_mainnet.db"
    state = StateStore(":memory:" if cfg.dry_run else os.path.join(DATA_DIR, state_file))
    engine = TradeEngine(cfg, risk_manager, exchange, state)
    engine.sync_with_exchange()

    journal = SignalJournal(os.path.join(DATA_DIR, "signals_journal.csv"))
    monitor_task = asyncio.create_task(engine.run_monitor())  # noqa: F841 (keep a reference)
    await run(cfg, engine, journal)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ConfigError as e:
        logger.error("Configuration error: %s", e)
        sys.exit(2)  # run_bot.bat does not restart the bot on this code
