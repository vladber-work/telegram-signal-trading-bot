"""
Observation of additional signal sources (no trading).

Some sources do not contain all the parameters needed for trading, e.g. they give a coin,
a direction and a target but no stop-loss. The messages are in Russian, so the patterns
below contain Russian words; each parser lists them with a translation.
So the bot does NOT trade them and instead writes to observe_journal.csv:
  - every signal (coin, direction, entry/targets if present) + the Bybit price at the
    moment of the signal, so that different exit rules can be checked on candles later;
  - every other message of the source (updates such as "target hit", "closed manually"),
    with the ID of the message it replies to.
"""
import csv
import logging
import os
import re
from datetime import timezone

logger = logging.getLogger("observer")

FIELDS = [
    "time", "source", "event", "msg_id", "reply_to", "symbol", "direction",
    "entry", "targets", "leverage", "size_pct", "bybit_symbol", "multiplier",
    "bybit_price", "note", "text",
]

_NUM = r"(\d+(?:[.,]\d+)?)"


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def parse_hashtag_signal(text: str) -> dict | None:
    """Lines: "#COIN/USDT", direction, leverage range, take-profit in % (no stop-loss).

    Keywords: ЛОНГ = long, ШОРТ = short, Плечо = leverage, Тп = take-profit.
    """
    m = re.search(r"#([A-Za-z0-9]+)\s*/\s*USDT\b[\s\S]{0,40}?\b(LONG|SHORT|ЛОНГ|ШОРТ)\b", text, re.I)
    if not m:
        return None
    sig = {"symbol": m.group(1).upper() + "USDT",
           "direction": "long" if m.group(2).lower() in ("long", "лонг") else "short"}
    lev = re.search(r"Плечо\s*:?\s*(\d+)\s*x?\s*-\s*(\d+)\s*x", text, re.I)
    if lev:
        sig["leverage"] = f"{lev.group(1)}-{lev.group(2)}"
    tp = re.search(r"Т[пp]\s*:?\s*(\d+)\s*%", text, re.I)
    if tp:
        sig["note"] = f"TP {tp.group(1)}% (incl. leverage)"
    return sig


def parse_plain_signal(text: str) -> dict | None:
    """Lines: "COINUSDT direction", entry, target(s), position size in % and leverage (no stop-loss).

    Keywords: лонг = long, шорт = short, Вход = entry, Цель/Цели = target(s),
    депозита = of the deposit, и ниже = or lower, и выше = or higher.
    """
    m = re.search(r"\b([A-Z0-9]{1,20})USDT\s+(лонг|шорт|long|short)\b", text, re.I)
    if not m or not re.search(r"\bВход\b", text, re.I):
        return None
    sig = {"symbol": m.group(1).upper() + "USDT",
           "direction": "long" if m.group(2).lower() in ("long", "лонг") else "short"}
    e = re.search(r"Вход\s*:?\s*" + _NUM, text, re.I)
    if e:
        sig["entry"] = _num(e.group(1))
    targets = []
    for line in re.findall(r"Цел[ьи][^\n]*", text, re.I):
        targets += [_num(x) for x in re.findall(_NUM, line)]
    if targets:
        sig["targets"] = targets
    s = re.search(_NUM + r"\s*%\s*(?:депозита\s*)?(\d+)\s*[xх]", text, re.I)
    if s:
        sig["size_pct"] = _num(s.group(1))
        sig["leverage"] = s.group(2)
    if re.search(r"Вход\s*:?\s*[\d.,]+\s*и\s*ниже", text, re.I):
        sig["note"] = "entry 'or lower'"
    elif re.search(r"Вход\s*:?\s*[\d.,]+\s*и\s*выше", text, re.I):
        sig["note"] = "entry 'or higher'"
    return sig


OBSERVE_PARSERS = {
    "hashtag": parse_hashtag_signal,
    "plain": parse_plain_signal,
}


class Observer:
    def __init__(self, exchange=None, path: str = "observe_journal.csv"):
        self.exchange = exchange
        self.path = path

    def _bybit_price(self, symbol: str) -> tuple[str, str, str, str]:
        """(bybit_symbol, multiplier, price, note): Bybit contract price at the moment of the signal."""
        if not self.exchange:
            return "", "", "", "exchange not connected"
        try:
            ccxt_symbol, mult = self.exchange.resolve_market(symbol)
        except Exception:
            return "", "", "", "not listed on Bybit (futures)"
        try:
            price = self.exchange.get_current_price(ccxt_symbol)
            return ccxt_symbol, str(mult), f"{price:.10g}", ""
        except Exception as e:
            return ccxt_symbol, str(mult), "", f"price not fetched: {e}"[:120]

    def _write(self, row: dict) -> None:
        new_file = not os.path.exists(self.path)
        try:
            with open(self.path, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                if new_file:
                    w.writeheader()
                w.writerow({k: row.get(k, "") for k in FIELDS})
        except Exception as e:  # the observer journal must never crash the bot
            logger.warning("Could not write to %s: %s", self.path, e)

    def handle(self, source_name: str, parser: str, msg, edited: bool = False,
               topic_id: int | None = None) -> None:
        text = msg.raw_text or ""
        reply = getattr(msg, "reply_to", None)
        reply_to = getattr(reply, "reply_to_msg_id", None) if reply else None
        if reply_to is not None and reply_to == topic_id:
            reply_to = None  # the message was just posted into the topic, it is not a reply
        stamp = (getattr(msg, "edit_date", None) if edited else None) or msg.date
        row = {
            "time": stamp.astimezone(timezone.utc).isoformat(sep=" ", timespec="seconds"),
            "source": source_name,
            "msg_id": msg.id,
            "reply_to": reply_to or "",
            "text": text.replace("\r", " ").replace("\n", " | ")[:500],
        }
        sig = None
        try:
            sig = OBSERVE_PARSERS[parser](text) if text else None
        except Exception as e:
            logger.warning("[%s] Message parse error: %s", source_name, e)

        if sig:
            row["event"] = "signal_edit" if edited else "signal"
            row.update({
                "symbol": sig["symbol"], "direction": sig["direction"],
                "entry": sig.get("entry", ""),
                "targets": ";".join(f"{t:g}" for t in sig.get("targets", [])),
                "leverage": sig.get("leverage", ""), "size_pct": sig.get("size_pct", ""),
            })
            bsym, mult, price, note = self._bybit_price(sig["symbol"])
            row.update({"bybit_symbol": bsym, "multiplier": mult, "bybit_price": price,
                        "note": "; ".join(x for x in (sig.get("note", ""), note) if x)})
            logger.info(
                "[%s] Observed (no trading): %s %s, entry=%s, targets=%s, Bybit price=%s %s",
                source_name, sig["symbol"], sig["direction"], row["entry"] or "-",
                row["targets"] or "-", price or "-", f"({row['note']})" if row["note"] else "",
            )
        else:
            row["event"] = "edit" if edited else ("media" if not text else "message")
            if text:
                logger.info("[%s] Message (reply to %s): %r", source_name,
                            reply_to or "-", text[:80].replace("\n", " "))
        self._write(row)
