import os
import sys

import pytest

# Make the project modules importable from the tests folder.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Simulated time for the trading code: no test waits for real."""
    from fake_exchange import FakeClock

    import exchange_client
    import trade_engine

    fake_clock = FakeClock()
    monkeypatch.setattr(exchange_client, "time", fake_clock)
    monkeypatch.setattr(trade_engine, "time", fake_clock)
    return fake_clock
