import asyncio
import logging
import os
import sys

import ccxt

from config import DATA_DIR, LOG_DIR, Config, ConfigError, load_config
from exchange_client import ExchangeClient, MarketData
from journal import SignalJournal
from risk_manager import RiskManager
from state import StateStore
from telegram_listener import run
from trade_engine import TradeEngine

logger = logging.getLogger("main")


def setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(os.path.join(LOG_DIR, "bot.log"), encoding="utf-8"),
        ],
    )


def connect(cfg: Config) -> tuple[ExchangeClient | None, MarketData | None]:
    """Returns (trading client, market data). In a dry run there is no trading client and the
    API keys are not used, even if they are set."""
    if cfg.dry_run:
        try:
            market = MarketData()
        except ccxt.BaseError as e:
            logger.warning(
                "DRY_RUN is on, but Bybit market data is not available (it is blocked in some "
                "countries): %s. Continuing offline: the entry zone and the lot size are NOT checked.",
                str(e)[:200])
            return None, None
        logger.info("DRY_RUN is on: real public prices, no account, orders are only logged.")
        return None, market

    exchange = ExchangeClient(cfg.bybit_api_key, cfg.bybit_api_secret, cfg.bybit_testnet)
    logger.info("Connected to Bybit. USDT balance: %.2f", exchange.get_usdt_balance())
    # On a Bybit UTA account the margin mode is account-wide, so it is switched once at startup.
    exchange.ensure_isolated_margin("BTC/USDT:USDT")
    return exchange, exchange


async def main() -> None:
    cfg = load_config()

    logger.info(
        "Starting. DRY_RUN=%s, TESTNET=%s, MAX_LEVERAGE=%sx, RISK_PER_TRADE=%s%%",
        cfg.dry_run, cfg.bybit_testnet, cfg.max_leverage, cfg.risk_per_trade_pct,
    )

    exchange, market = connect(cfg)
    os.makedirs(DATA_DIR, exist_ok=True)
    risk_manager = RiskManager(cfg)
    # A dry run has no real positions to remember. Testnet and mainnet must never share state.
    state_file = "state_testnet.db" if cfg.bybit_testnet else "state_mainnet.db"
    state = StateStore(":memory:" if cfg.dry_run else os.path.join(DATA_DIR, state_file))
    engine = TradeEngine(cfg, risk_manager, exchange, state, market)
    engine.sync_with_exchange()

    journal = SignalJournal(os.path.join(DATA_DIR, "signals_journal.csv"))
    monitor_task = asyncio.create_task(engine.run_monitor())  # noqa: F841 (keep a reference)
    await run(cfg, engine, journal)


if __name__ == "__main__":
    setup_logging()
    try:
        asyncio.run(main())
    except ConfigError as e:
        logger.error("Configuration error: %s", e)
        sys.exit(2)  # run_bot.bat does not restart the bot on this code
