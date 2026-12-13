"""
CSV journal of signals and channel status updates (signals_journal.csv).

Why: testnet prices differ from mainnet, so testnet results say little about
a channel. But every channel reports how each signal ended (TP1, stop,
profit/loss percent). The journal collects this for ALL sources, including
observe-only ones, so the channel's self-reported statistics can be
computed later.

This is data the channel reports about itself (not verified by the exchange).

Do not keep the file open in Excel while the bot runs: Windows locks it for writing.
The bot will not crash: it keeps the rows in memory and appends them once the file
is free again. It is still easier to copy the file and open the copy.
"""
import csv
import logging
import os
import time
from datetime import datetime, timezone

logger = logging.getLogger("journal")

FIELDS = [
    "time", "source", "mode", "event", "symbol", "direction", "entry_low",
    "entry_high", "stop_loss", "leverage", "targets", "tp_number",
    "result_pct", "period",
]


class SignalJournal:
    def __init__(self, path: str = "signals_journal.csv", dedup_seconds: int = 1800):
        self.path = path
        self._dedup_seconds = dedup_seconds
        self._recent: dict[str, float] = {}
        self._pending: list[dict] = []

    def _seen(self, key: str) -> bool:
        """Channels send the same message 2-4 times; do not write duplicates."""
        now = time.time()
        self._recent = {k: t for k, t in self._recent.items() if now - t < self._dedup_seconds}
        if key in self._recent:
            return True
        self._recent[key] = now
        return False

    def _write(self, row: dict) -> None:
        self._pending.append(row)
        try:
            new_file = not os.path.exists(self.path)
            with open(self.path, "a", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=FIELDS)
                if new_file:
                    writer.writeheader()
                for r in self._pending:
                    writer.writerow(r)
            self._pending.clear()
        except OSError as e:
            logger.warning(
                "Cannot write the journal (%s): is the file open in another program? "
                "Rows queued: %d, will append them on the next write.", e, len(self._pending),
            )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(sep=" ", timespec="seconds")

    def log_signal(self, source: str, mode: str, signal) -> None:
        if self._seen(f"S|{source}|{signal.dedup_key}"):
            return
        self._write({
            "time": self._now(), "source": source, "mode": mode, "event": "signal",
            "symbol": signal.symbol, "direction": signal.direction,
            "entry_low": signal.entry_low, "entry_high": signal.entry_high,
            "stop_loss": signal.stop_loss, "leverage": signal.leverage,
            "targets": ";".join(str(t) for t in signal.targets),
        })

    def log_status(self, source: str, mode: str, event) -> None:
        key = f"E|{source}|{event.kind}|{event.symbol}|{event.tp_number}|{event.result_pct}"
        if self._seen(key):
            return
        self._write({
            "time": self._now(), "source": source, "mode": mode, "event": event.kind,
            "symbol": f"{event.symbol}USDT", "tp_number": event.tp_number if event.tp_number else "",
            "result_pct": event.result_pct if event.result_pct is not None else "",
            "period": event.period or "",
        })
