"""
Parsing of text messages from a signal channel.

The signal format was taken directly from real channel messages, so the
regular expressions are tailored to it. If the channel changes its format, the parser
simply stops matching and silently ignores the messages
(this is safer than crashing or opening a trade from wrongly parsed data).
"""
import hashlib
import re
from dataclasses import dataclass, field

# Number: integer part, optional fraction, optional exponent (5.37e-06)
NUM = r"\d+\.?\d*(?:[eE][-+]?\d+)?"


@dataclass
class TradeSignal:
    signal_id: str
    symbol: str            # e.g. "BTCUSDT", as in the message, without a slash
    direction: str          # "long" or "short"
    entry_low: float
    entry_high: float
    leverage: int
    stop_loss: float
    targets: list[float] = field(default_factory=list)

    @property
    def dedup_key(self) -> str:
        """
        Key used to drop duplicates. Channels really do send the same
        signal several times in a row, so dedup is by content, not by the
        Telegram message ID (duplicates have different message_id values).
        """
        raw = f"{self.symbol}|{self.direction}|{self.entry_low}|{self.entry_high}|{self.stop_loss}"
        return hashlib.sha256(raw.encode()).hexdigest()

    @property
    def entry_mid(self) -> float:
        return (self.entry_low + self.entry_high) / 2


def parse_new_signal(text: str) -> TradeSignal | None:
    """Tries to recognize a message as a new trade signal."""
    id_match = re.search(r"Signal ID:\s*(\d+)", text)
    symbol_match = re.search(r"#(\w+USDT)\b", text)
    zone_match = re.search(
        rf"(Long|Short) Entry Zone:\s*({NUM})-({NUM})", text
    )
    leverage_match = re.search(r"Leverage:\s*(\d+)x", text)
    sl_match = re.search(rf"Stop-Loss:\s*({NUM})", text)
    targets = re.findall(rf"Target\s*\d+:\s*({NUM})", text)

    if not (id_match and symbol_match and zone_match and leverage_match and sl_match):
        return None  # not a new-signal message

    return TradeSignal(
        signal_id=id_match.group(1),
        symbol=symbol_match.group(1),
        direction=zone_match.group(1).lower(),
        entry_low=float(zone_match.group(2)),
        entry_high=float(zone_match.group(3)),
        leverage=int(leverage_match.group(1)),
        stop_loss=float(sl_match.group(1)),
        targets=[float(t) for t in targets],
    )


def parse_closed_opposite(text: str) -> str | None:
    """Returns the symbol (e.g. 'BTC') if this is a message about a close
    caused by an opposite signal."""
    m = re.search(r"#(\w+)/USDT Closed due to opposite direction signal", text)
    return m.group(1) if m else None


def parse_tp1_hit(text: str) -> str | None:
    """Returns the symbol if this is a 'Target 1 reached' message."""
    m = re.search(r"#(\w+)/USDT Take-Profit target 1\b", text)
    return m.group(1) if m else None


def parse_other_target_hit(text: str) -> str | None:
    """Returns the symbol for Target 2/3/4 messages. These need no action
    from the bot (the exchange already does the partial close through the
    pre-placed TP orders), but they are recognized explicitly instead of
    falling into the generic 'not recognized' bucket."""
    m = re.search(r"#(\w+)/USDT Take-Profit target [234]\b", text)
    return m.group(1) if m else None


def parse_all_targets_achieved(text: str) -> str | None:
    """Returns the symbol if this is an 'All targets achieved' message."""
    m = re.search(r"#(\w+)/USDT All targets achieved", text)
    return m.group(1) if m else None


def parse_closed_stoploss(text: str) -> str | None:
    """Returns the symbol if the position was closed by stop-loss (any wording)."""
    m = re.search(r"#(\w+)/USDT Closed at stoploss", text)
    return m.group(1) if m else None


def parse_stop_target_hit(text: str) -> str | None:
    """Returns the symbol for a direct stop-loss hit before any target was
    reached (the channel words it differently from parse_closed_stoploss)."""
    m = re.search(r"#(\w+)/USDT Stop Target Hit", text)
    return m.group(1) if m else None


def to_ccxt_symbol(raw_symbol: str) -> str:
    """
    Converts 'BTCUSDT' (as in the channel hashtag) to the ccxt format for
    Bybit perpetual futures: 'BTC/USDT:USDT'.
    """
    if not raw_symbol.endswith("USDT"):
        raise ValueError(f"Unexpected ticker format: {raw_symbol}")
    base = raw_symbol[: -len("USDT")]
    return f"{base}/USDT:USDT"



# ======================================================================
# Second signal format (another channel)
# ======================================================================
# Price with optional thousands separators ("84,200.5") and an exponent.
NUM_PRICE = r"\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?"


def _price(raw: str) -> float:
    return float(raw.replace(",", ""))


def parse_new_signal_alt(text: str) -> TradeSignal | None:
    """
    Format (taken from real messages):

        #SIGNAL (SOL/USDT)
        Open LONG at price between $119.6 - $120.9 with X25 leverage.
        Targets:
        1) Close the order at the price $121.9   (... up to 5 targets)
        STOP LOSS: $115.6

    The SHORT format has not been seen yet: it is assumed to be "Open SHORT ...".
    If it turns out different, the message is simply not recognized (safe).
    """
    head = re.search(r"#SIGNAL\s*\(\s*(\w+)\s*/\s*USDT\s*\)", text, re.I)
    body = re.search(
        rf"Open\s+(LONG|SHORT)\s+at\s+price\s+between\s+\$?\s*({NUM_PRICE})\s*-\s*\$?\s*({NUM_PRICE})"
        rf"\s+with\s+X(\d+)\s+leverage",
        text, re.I,
    )
    stop = re.search(rf"STOP\s*LOSS\s*:\s*\$?\s*({NUM_PRICE})", text, re.I)
    targets = re.findall(rf"Close\s+the\s+order\s+at\s+the\s+price\s+\$?\s*({NUM_PRICE})", text, re.I)

    if not (head and body and stop and targets):
        return None

    return TradeSignal(
        signal_id="",
        symbol=f"{head.group(1).upper()}USDT",
        direction=body.group(1).lower(),
        entry_low=_price(body.group(2)),
        entry_high=_price(body.group(3)),
        leverage=int(body.group(4)),
        stop_loss=_price(stop.group(1)),
        targets=[_price(t) for t in targets],
    )


def validate_signal(signal: TradeSignal, entry: float | None = None) -> str | None:
    """Basic sanity check. Returns the rejection reason or None.
    Protects against a wrongly parsed message: the stop must be on the losing
    side of the entry, the targets on the winning side. `entry` is the price to check
    against, by default the middle of the entry zone."""
    entry = signal.entry_mid if entry is None else entry
    if entry <= 0 or signal.stop_loss <= 0 or not signal.targets:
        return "zero prices or no targets"
    if signal.direction == "long":
        if signal.stop_loss >= entry:
            return "for a long the stop-loss must be below the entry"
        if any(t <= entry for t in signal.targets):
            return "for a long the targets must be above the entry"
    else:
        if signal.stop_loss <= entry:
            return "for a short the stop-loss must be above the entry"
        if any(t >= entry for t in signal.targets):
            return "for a short the targets must be below the entry"
    return None


# ======================================================================
# Status messages (same format for both channel types)
# ======================================================================
@dataclass
class StatusEvent:
    kind: str                      # entered | tp | all_targets | closed_stoploss | stop | opposite | cancelled
    symbol: str                    # without /USDT, e.g. "SOL"
    tp_number: int | None = None
    result_pct: float | None = None   # +profit / -loss in % of margin (as the channel reports it)
    period: str | None = None


_STATUS_PATTERNS = [
    ("cancelled", re.compile(r"#(\w+)/USDT\s+Cancelled")),
    ("opposite", re.compile(r"#(\w+)/USDT Closed due to opposite direction signal")),
    ("closed_stoploss", re.compile(r"#(\w+)/USDT Closed at stoploss")),
    ("stop", re.compile(r"#(\w+)/USDT Stop Target Hit")),
    ("all_targets", re.compile(r"#(\w+)/USDT All targets achieved")),
    ("tp", re.compile(r"#(\w+)/USDT Take-Profit target (\d+)")),
    ("entered", re.compile(r"#(\w+)/USDT Entered entry zone")),
]


def parse_status_event(text: str) -> StatusEvent | None:
    for kind, pattern in _STATUS_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        result = None
        profit = re.search(r"Profit:\s*([\d.]+)%", text)
        loss = re.search(r"Loss:\s*([\d.]+)%", text)
        if profit:
            result = float(profit.group(1))
        elif loss:
            result = -float(loss.group(1))
        period = re.search(r"Period:\s*([^\n\u23f0]+)", text)
        return StatusEvent(
            kind=kind,
            symbol=m.group(1),
            tp_number=int(m.group(2)) if kind == "tp" else None,
            result_pct=result,
            period=period.group(1).strip() if period else None,
        )
    return None
