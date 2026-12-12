"""Tests for settings validation: a mistake in .env must stop the bot, not enable live trading."""
import os

import pytest
from dotenv import dotenv_values

from config import ConfigError, load_config

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", ".env.example")


@pytest.fixture
def env(monkeypatch):
    """The shipped .env.example plus fake Telegram values; a real .env cannot leak in."""
    for name, value in dotenv_values(EXAMPLE).items():
        monkeypatch.setenv(name, value or "")
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "fake")
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID", "-1")
    return monkeypatch


def test_example_env_is_safe(env):
    cfg = load_config()
    assert cfg.dry_run is True and cfg.bybit_testnet is True
    assert [(s.name, s.mode) for s in cfg.sources] == [("primary", "trade")]


@pytest.mark.parametrize("name", ["DRY_RUN", "BYBIT_TESTNET"])
def test_safety_switch_typo_stops_the_bot(env, name):
    # With keys present nothing else would stop the bot from trading.
    env.setenv("BYBIT_API_KEY", "fake")
    env.setenv("BYBIT_API_SECRET", "fake")
    for typo in ("ture", "y", "flase", "2"):
        env.setenv(name, typo)
        with pytest.raises(ConfigError, match=name):
            load_config()


@pytest.mark.parametrize("value", ["", "   ", None])
def test_empty_or_unset_safety_switch_means_safe_mode(env, value):
    for name in ("DRY_RUN", "BYBIT_TESTNET"):
        if value is None:
            env.delenv(name)
        else:
            env.setenv(name, value)
    cfg = load_config()
    assert cfg.dry_run is True and cfg.bybit_testnet is True


def test_explicit_false_still_works(env):
    env.setenv("DRY_RUN", " False ")
    env.setenv("BYBIT_API_KEY", "fake")
    env.setenv("BYBIT_API_SECRET", "fake")
    cfg = load_config()
    assert cfg.dry_run is False and cfg.bybit_testnet is True


def test_real_orders_need_keys(env):
    env.setenv("DRY_RUN", "false")
    with pytest.raises(ConfigError, match="API keys are not set"):
        load_config()


@pytest.mark.parametrize("name, value", [
    ("RISK_PER_TRADE_PCT", "0"),
    ("RISK_PER_TRADE_PCT", "-1"),
    ("RISK_PER_TRADE_PCT", "50"),
    ("RISK_PER_TRADE_PCT", "nan"),
    ("RISK_PER_TRADE_PCT", "1,5"),
    ("MAX_LEVERAGE", "0"),
    ("MAX_LEVERAGE", "5.5"),
    ("MAX_DAILY_LOSS_PCT", "inf"),
    ("MAX_SIGNAL_AGE_SEC", "-1"),
    ("ENTRY_MODE", "limt"),
    ("PRIMARY_MODE", "off"),
])
def test_invalid_values_rejected(env, name, value):
    env.setenv(name, value)
    with pytest.raises(ConfigError, match=name):
        load_config()


def test_invalid_id_is_not_repeated_in_the_error(env):
    env.setenv("TELEGRAM_CHANNEL_ID", "12345x")
    with pytest.raises(ConfigError) as e:
        load_config()
    assert "TELEGRAM_CHANNEL_ID" in str(e.value) and "12345x" not in str(e.value)


def test_missing_channel_id(env):
    env.setenv("TELEGRAM_CHANNEL_ID", "")
    with pytest.raises(ConfigError, match="TELEGRAM_CHANNEL_ID is not set"):
        load_config()


def test_optional_sources(env):
    env.setenv("SECONDARY_CHANNEL_ID", "-2")
    env.setenv("PLAIN_CHANNEL_ID", "-3")
    env.setenv("PLAIN_SENDER_ID", "7")
    sources = load_config().sources
    assert [(s.name, s.chat_id, s.mode) for s in sources] == [
        ("primary", -1, "trade"), ("secondary", -2, "observe"), ("plain", -3, "observe")]
    assert sources[-1].sender_id == 7
