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


class ConfigError(ValueError):
    """A setting is missing or invalid. The bot must not start with it."""


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _raw(name: str) -> str:
    """The variable without surrounding spaces; empty and unset are the same thing."""
    return os.getenv(name, "").strip()


def get_bool(name: str, default: bool) -> bool:
    """Unknown values are an error, not False: a typo in DRY_RUN must never enable
    live trading."""
    value = _raw(name).lower()
    if not value:
        return default
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be 'true' or 'false', not {value!r}")


def _get_number(name: str, default, cast, low: float, high: float):
    value = _raw(name)
    if not value:
        return default
    try:
        number = cast(value)
    except ValueError:
        kind = "a whole number" if cast is int else "a number"
        raise ConfigError(f"{name} must be {kind}, not {value!r}") from None
    if not low <= number <= high:  # also rejects nan
        raise ConfigError(f"{name} must be between {low} and {high}, not {value}")
    return number


def _get_int(name: str, default: int, low: int, high: int) -> int:
    return _get_number(name, default, int, low, high)


def _get_float(name: str, default: float, low: float, high: float) -> float:
    return _get_number(name, default, float, low, high)


def _get_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    value = _raw(name).lower() or default
    if value not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}, not {value!r}")
    return value


def _get_id(name: str) -> int | None:
    """Optional Telegram ID. The value is private, so it is not repeated in the error."""
    value = _raw(name)
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number") from None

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


def load_config() -> Config:
    channel_id = _get_id("TELEGRAM_CHANNEL_ID")
    if channel_id is None:
        raise ConfigError(
            "TELEGRAM_CHANNEL_ID is not set in .env. "
            "Run get_chat_ids.py to find the right value."
        )

    day = 24 * 3600
    cfg = Config(
        telegram_api_id=_get_id("TELEGRAM_API_ID") or 0,
        telegram_api_hash=_raw("TELEGRAM_API_HASH"),
        telegram_phone=_raw("TELEGRAM_PHONE"),
        telegram_channel_id=channel_id,
        telegram_topic_id=_get_id("TELEGRAM_TOPIC_ID"),
        bybit_api_key=_raw("BYBIT_API_KEY"),
        bybit_api_secret=_raw("BYBIT_API_SECRET"),
        bybit_testnet=get_bool("BYBIT_TESTNET", True),
        dry_run=get_bool("DRY_RUN", True),
        risk_per_trade_pct=_get_float("RISK_PER_TRADE_PCT", 1.0, 0.01, 10),
        max_concurrent_positions=_get_int("MAX_CONCURRENT_POSITIONS", 3, 1, 100),
        max_leverage=_get_int("MAX_LEVERAGE", 5, 1, 100),
        max_daily_loss_pct=_get_float("MAX_DAILY_LOSS_PCT", 5.0, 0.1, 100),
        auto_close_on_opposite=get_bool("AUTO_CLOSE_ON_OPPOSITE", True),
        move_to_breakeven_on_tp1=get_bool("MOVE_TO_BREAKEVEN_ON_TP1", True),
        entry_zone_tolerance_pct=_get_float("ENTRY_ZONE_TOLERANCE_PCT", 0.3, 0, 10),
        # A lower bound of 0 below means that 0 switches the feature off
        max_signal_age_sec=_get_int("MAX_SIGNAL_AGE_SEC", 120, 0, day),
        min_tp_legs=_get_int("MIN_TP_LEGS", 2, 1, 20),
        cancel_close_window_sec=_get_int("CANCEL_CLOSE_WINDOW_SEC", 600, 0, day),
        tp_monitor_interval_sec=_get_int("TP_MONITOR_INTERVAL_SEC", 30, 0, day),
        time_resync_interval_sec=_get_int("TIME_RESYNC_INTERVAL_SEC", 600, 0, day),
        entry_mode=_get_choice("ENTRY_MODE", "market", ("market", "limit")),
        entry_limit_timeout_sec=_get_int("ENTRY_LIMIT_TIMEOUT_SEC", 10, 1, 300),
    )

    modes = ("trade", "observe")
    cfg.sources = [Source("primary", "primary", cfg.telegram_channel_id, cfg.telegram_topic_id,
                          _get_choice("PRIMARY_MODE", "trade", modes))]
    secondary_chat = _get_id("SECONDARY_CHANNEL_ID")
    if secondary_chat is not None:
        cfg.sources.append(Source("secondary", "secondary", secondary_chat,
                                  _get_id("SECONDARY_TOPIC_ID"),
                                  _get_choice("SECONDARY_MODE", "observe", modes)))

    # Observe-only sources (no trading): written to observe_journal.csv.
    # To disable a source, leave its chat ID empty in .env.
    hashtag_chat = _get_id("HASHTAG_CHANNEL_ID")
    if hashtag_chat is not None:
        cfg.sources.append(Source("hashtag", "hashtag", hashtag_chat,
                                  _get_id("HASHTAG_TOPIC_ID"), "observe"))
    plain_chat = _get_id("PLAIN_CHANNEL_ID")
    if plain_chat is not None:
        cfg.sources.append(Source("plain", "plain", plain_chat, _get_id("PLAIN_TOPIC_ID"),
                                  "observe", _get_id("PLAIN_SENDER_ID")))

    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        raise ConfigError("TELEGRAM_API_ID / TELEGRAM_API_HASH are not set in .env")

    if not cfg.dry_run and (not cfg.bybit_api_key or not cfg.bybit_api_secret):
        raise ConfigError(
            "DRY_RUN=false, but Bybit API keys are not set. "
            "Either add the keys or set DRY_RUN=true."
        )

    return cfg
