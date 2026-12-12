"""Tests for position sizing and leverage limits."""
from types import SimpleNamespace

import pytest

from risk_manager import RiskManager


def make(risk_pct=0.7, max_leverage=25, max_positions=10, max_daily_loss=5.0):
    return RiskManager(SimpleNamespace(
        risk_per_trade_pct=risk_pct, max_leverage=max_leverage,
        max_concurrent_positions=max_positions, max_daily_loss_pct=max_daily_loss,
    ))


def test_loss_at_stop_equals_risk_budget():
    rm = make(risk_pct=1.0)
    r = rm.calculate_position_size(account_balance=1000, entry_price=100, stop_loss_price=95, signal_leverage=10)
    loss_at_stop = r.quantity * (100 - 95)
    assert loss_at_stop == pytest.approx(10.0)          # 1% of 1000
    assert r.margin_required == pytest.approx(r.quantity * 100 / r.leverage_used)


def test_risk_does_not_depend_on_signal_leverage():
    rm = make()
    a = rm.calculate_position_size(900, 2.0, 1.9, 5)
    b = rm.calculate_position_size(900, 2.0, 1.9, 25)
    assert a.quantity == pytest.approx(b.quantity)


def test_short_position_sizing():
    rm = make(risk_pct=0.5)
    r = rm.calculate_position_size(2000, 50, 52.5, 10)
    assert r.quantity * (52.5 - 50) == pytest.approx(10.0)


@pytest.mark.parametrize("stop_pct, expected", [(5, 13), (3, 20), (1, 25)])
def test_leverage_capped_so_liquidation_stays_beyond_stop(stop_pct, expected):
    rm = make(max_leverage=25)
    assert rm.safe_leverage(100, 100 * (1 - stop_pct / 100), 25) == expected


def test_leverage_never_above_signal_or_config():
    rm = make(max_leverage=10)
    assert rm.safe_leverage(100, 99, 25) == 10
    assert rm.safe_leverage(100, 99, 3) == 3
    assert rm.safe_leverage(100, 50, 25) >= 1


def test_entry_equal_to_stop_rejected():
    with pytest.raises(ValueError):
        make().calculate_position_size(1000, 100, 100, 10)


def test_global_limits():
    rm = make(max_positions=3, max_daily_loss=5.0)
    assert rm.can_open_new_trade(2, -1.0) == (True, "")
    ok, reason = rm.can_open_new_trade(3, 0.0)
    assert not ok and "concurrent positions" in reason
    ok, reason = rm.can_open_new_trade(0, -5.0)
    assert not ok and "Daily loss limit" in reason
