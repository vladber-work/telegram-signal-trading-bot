"""
Loading and validating settings from the .env file.

All "magic numbers" (risk limits, modes) live here in one place,
so you do not have to hunt for them across the code.
"""
import os
from dataclasses import dataclass, field
from dotenv import load_dotenv

load_dotenv()

# Where runtime files go. Both folders are git-ignored.
DATA_DIR = os.getenv("DATA_DIR", "data")   # signal journals
LOG_DIR = os.getenv("LOG_DIR", "logs")     # bot.log


def _get_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _get_int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value else default


def _get_float(name: str, default: float) -> float:
    value = os.getenv(name)
    return float(value) if value else default


@dataclass
class Source:
    """One signal source: a chat (+ optional topic) and a message format."""
    name: str          # source name used in logs and journals, e.g. "primary"
    parser: str        # which parser to apply
    chat_id: int
    topic_id: int | None
    mode: str          # "trade" places orders; "observe" only parses and writes to the journal
    sender_id: int | None = None  # if set, only messages from this author are used


@dataclass
class Config:
    # Telegram
    telegram_api_id: int
    telegram_api_hash: str
    telegram_phone: str
    telegram_channel_id: int
    telegram_topic_id: int | None

    # Bybit
    bybit_api_key: str
    bybit_api_secret: str
    bybit_testnet: bool

    # Modes and risk
    dry_run: bool
    risk_per_trade_pct: float
    max_concurrent_positions: int
    max_leverage: int
    max_daily_loss_pct: float
    auto_close_on_opposite: bool
    move_to_breakeven_on_tp1: bool
    entry_zone_tolerance_pct: float
    max_signal_age_sec: int = 120
    min_tp_legs: int = 2
    cancel_close_window_sec: int = 600
    tp_monitor_interval_sec: int = 30
    time_resync_interval_sec: int = 600
    entry_mode: str = "market"
    entry_limit_timeout_sec: int = 10
    sources: list = field(default_factory=list)

    def get_sources(self) -> list:
        """List of sources; if not set, a single primary source from the base settings."""
        if self.sources:
            return self.sources
        return [Source("primary", "primary", self.telegram_channel_id, self.telegram_topic_id, "trade")]


def _get_mode(name: str, default: str) -> str:
    value = os.getenv(name, default).strip().lower() or default
    if value not in ("trade", "observe"):
        raise ValueError(f"{name} must be 'trade' or 'observe', not {value!r}")
    return value


def _get_entry_mode() -> str:
    value = os.getenv("ENTRY_MODE", "market").strip().lower() or "market"
    if value not in ("market", "limit"):
        raise ValueError(f"ENTRY_MODE must be 'market' or 'limit', not {value!r}")
    return value


def load_config() -> Config:
    channel_id_raw = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
    topic_id_raw = os.getenv("TELEGRAM_TOPIC_ID", "").strip()

    if not channel_id_raw:
        raise ValueError(
            "TELEGRAM_CHANNEL_ID is not set in .env. "
            "Run get_chat_ids.py to find the right value."
        )

    cfg = Config(
        telegram_api_id=_get_int("TELEGRAM_API_ID", 0),
        telegram_api_hash=os.getenv("TELEGRAM_API_HASH", ""),
        telegram_phone=os.getenv("TELEGRAM_PHONE", ""),
        telegram_channel_id=int(channel_id_raw),
        telegram_topic_id=int(topic_id_raw) if topic_id_raw else None,
        bybit_api_key=os.getenv("BYBIT_API_KEY", ""),
        bybit_api_secret=os.getenv("BYBIT_API_SECRET", ""),
        bybit_testnet=_get_bool("BYBIT_TESTNET", True),
        dry_run=_get_bool("DRY_RUN", True),
        risk_per_trade_pct=_get_float("RISK_PER_TRADE_PCT", 1.0),
        max_concurrent_positions=_get_int("MAX_CONCURRENT_POSITIONS", 3),
        max_leverage=_get_int("MAX_LEVERAGE", 5),
        max_daily_loss_pct=_get_float("MAX_DAILY_LOSS_PCT", 5.0),
        auto_close_on_opposite=_get_bool("AUTO_CLOSE_ON_OPPOSITE", True),
        move_to_breakeven_on_tp1=_get_bool("MOVE_TO_BREAKEVEN_ON_TP1", True),
        entry_zone_tolerance_pct=_get_float("ENTRY_ZONE_TOLERANCE_PCT", 0.3),
        max_signal_age_sec=_get_int("MAX_SIGNAL_AGE_SEC", 120),
        min_tp_legs=_get_int("MIN_TP_LEGS", 2),
        cancel_close_window_sec=_get_int("CANCEL_CLOSE_WINDOW_SEC", 600),
        tp_monitor_interval_sec=_get_int("TP_MONITOR_INTERVAL_SEC", 30),
        time_resync_interval_sec=_get_int("TIME_RESYNC_INTERVAL_SEC", 600),
        entry_mode=_get_entry_mode(),
        entry_limit_timeout_sec=_get_int("ENTRY_LIMIT_TIMEOUT_SEC", 10),
    )

    cfg.sources = [Source("primary", "primary", cfg.telegram_channel_id, cfg.telegram_topic_id,
                          _get_mode("PRIMARY_MODE", "trade"))]
    secondary_chat = os.getenv("SECONDARY_CHANNEL_ID", "").strip()
    if secondary_chat:
        secondary_topic = os.getenv("SECONDARY_TOPIC_ID", "").strip()
        cfg.sources.append(Source(
            "secondary", "secondary", int(secondary_chat),
            int(secondary_topic) if secondary_topic else None,
            _get_mode("SECONDARY_MODE", "observe"),
        ))

    # Observe-only sources (no trading): written to observe_journal.csv.
    # To disable a source, leave its chat ID empty in .env.
    hashtag_chat = os.getenv("HASHTAG_CHANNEL_ID", "").strip()
    if hashtag_chat:
        hashtag_topic = os.getenv("HASHTAG_TOPIC_ID", "").strip()
        cfg.sources.append(Source("hashtag", "hashtag", int(hashtag_chat),
                                  int(hashtag_topic) if hashtag_topic else None, "observe"))
    plain_chat = os.getenv("PLAIN_CHANNEL_ID", "").strip()
    if plain_chat:
        plain_topic = os.getenv("PLAIN_TOPIC_ID", "").strip()
        plain_sender = os.getenv("PLAIN_SENDER_ID", "").strip()
        cfg.sources.append(Source("plain", "plain", int(plain_chat),
                                  int(plain_topic) if plain_topic else None, "observe",
                                  int(plain_sender) if plain_sender else None))

    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        raise ValueError("TELEGRAM_API_ID / TELEGRAM_API_HASH are not set in .env")

    if not cfg.dry_run and (not cfg.bybit_api_key or not cfg.bybit_api_secret):
        raise ValueError(
            "DRY_RUN=false, but Bybit API keys are not set. "
            "Either add the keys or set DRY_RUN=true."
        )

    return cfg
