"""
The bot's memory that must survive a restart, in a small SQLite database.

  - signals:   which channel messages have already been handled;
  - positions: what the bot knows about its open positions and the exchange does not
               (the source, the initial size, whether the stop is already at breakeven);
  - days:      the balance at the start of each day, the base of the daily loss limit.

The exchange stays the source of truth for what is really open: after a start the
positions are reconciled with it (TradeEngine.reconcile_positions).
"""
import sqlite3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id          INTEGER PRIMARY KEY,
    message_key TEXT UNIQUE,           -- "chat_id:message_id"; NULL if unknown
    dedup_key   TEXT NOT NULL,         -- hash of the signal content
    handled_at  REAL NOT NULL          -- unix time
);
CREATE INDEX IF NOT EXISTS signals_by_content ON signals (dedup_key, handled_at);

CREATE TABLE IF NOT EXISTS positions (
    symbol            TEXT PRIMARY KEY,
    direction         TEXT NOT NULL CHECK (direction IN ('long', 'short')),
    entry_price       REAL NOT NULL,
    ccxt_symbol       TEXT NOT NULL,
    multiplier        INTEGER NOT NULL,
    exchange_quantity REAL NOT NULL,
    breakeven_done    INTEGER NOT NULL,
    opened_at         REAL NOT NULL,
    source            TEXT              -- NULL if the bot did not open it
);

CREATE TABLE IF NOT EXISTS days (
    day           TEXT PRIMARY KEY,     -- YYYY-MM-DD, local time
    start_balance REAL NOT NULL
);
"""

_POSITION_FIELDS = ("direction", "entry_price", "ccxt_symbol", "multiplier",
                    "exchange_quantity", "breakeven_done", "opened_at", "source")


class StateStore:
    def __init__(self, path: str = ":memory:"):
        """The default keeps everything in memory only (dry run and tests)."""
        self._db = sqlite3.connect(path)
        self._db.executescript(_SCHEMA)

    def claim_signal(self, message_key: str | None, dedup_key: str, now: float, window: float) -> bool:
        """
        Marks a signal as handled. Returns False if it must be skipped: this very message has
        been handled before (at any time, even if its text has changed since), or a message
        with the same content came within the last `window` seconds.

        Called BEFORE any order is sent. If the bot crashes in between, the signal is lost,
        which is better than trading it twice.
        """
        with self._db:
            if self._db.execute("SELECT 1 FROM signals WHERE message_key = ?", (message_key,)).fetchone():
                return False
            repeated = self._db.execute(
                "SELECT 1 FROM signals WHERE dedup_key = ? AND handled_at > ?",
                (dedup_key, now - window)).fetchone()
            self._db.execute("INSERT INTO signals (message_key, dedup_key, handled_at) VALUES (?, ?, ?)",
                             (message_key, dedup_key, now))
        return repeated is None

    def release_signal(self, dedup_key: str, since: float) -> None:
        """Forgets a recently claimed signal that could not be handled."""
        with self._db:
            self._db.execute("DELETE FROM signals WHERE dedup_key = ? AND handled_at > ?", (dedup_key, since))

    def load_positions(self) -> dict[str, dict]:
        rows = self._db.execute(f"SELECT symbol, {', '.join(_POSITION_FIELDS)} FROM positions")
        positions = {symbol: dict(zip(_POSITION_FIELDS, values, strict=True)) for symbol, *values in rows}
        for position in positions.values():
            position["breakeven_done"] = bool(position["breakeven_done"])
        return positions

    def save_positions(self, positions: dict[str, dict]) -> None:
        """Replaces the whole table in one transaction: there are only a few rows."""
        marks = ", ".join("?" * (len(_POSITION_FIELDS) + 1))
        with self._db:
            self._db.execute("DELETE FROM positions")
            self._db.executemany(
                f"INSERT INTO positions (symbol, {', '.join(_POSITION_FIELDS)}) VALUES ({marks})",
                [(symbol, *(p[f] for f in _POSITION_FIELDS)) for symbol, p in positions.items()])

    def start_balance(self, day: str, current_balance: float) -> float:
        """The balance at the start of the day. The first call of a day records the current one."""
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO days (day, start_balance) VALUES (?, ?)",
                             (day, current_balance))
        return self._db.execute("SELECT start_balance FROM days WHERE day = ?", (day,)).fetchone()[0]
