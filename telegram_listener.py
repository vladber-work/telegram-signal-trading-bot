"""
Listens to several signal sources (chat + optional topic), determines which
source a message came from, parses it with that source's parser and either
trades it (mode=trade) or only writes it to the journal (mode=observe).

On the first run Telethon asks for a login code, which arrives in the
Telegram app itself. After that a session file (*.session) is created.
"""
import logging
import os

from telethon import TelegramClient, events

from config import DATA_DIR, Config, Source
from journal import SignalJournal
from observer import OBSERVE_PARSERS, Observer
from signal_parser import parse_new_signal, parse_new_signal_alt, parse_status_event
from trade_engine import TradeEngine

logger = logging.getLogger("telegram_listener")

# Which parser to apply to new signals of each source.
SIGNAL_PARSERS = {
    "primary": parse_new_signal,
    "secondary": parse_new_signal_alt,
}


def build_client(cfg: Config) -> TelegramClient:
    return TelegramClient("signal_bot_session", cfg.telegram_api_id, cfg.telegram_api_hash)


def _topic_id(event):
    """Topic ID of a message. Messages posted "directly into a topic" (all new
    signals) carry it in reply_to_msg_id while reply_to_top_id is empty; reply
    messages (TP1 status updates etc.) have both fields set."""
    reply = event.message.reply_to
    if not reply:
        return None
    return reply.reply_to_top_id or reply.reply_to_msg_id


def register_handlers(client: TelegramClient, cfg: Config, engine: TradeEngine,
                      journal: SignalJournal) -> None:
    sources: list[Source] = cfg.get_sources()
    chat_ids = sorted({s.chat_id for s in sources})
    observer = Observer(getattr(engine, "exchange", None),
                        os.path.join(DATA_DIR, "observe_journal.csv"))

    async def dispatch_status(source: Source, ev) -> None:
        """What to do with a status message for a source we trade."""
        if ev.kind == "opposite":
            logger.info("Channel reported a close of %s due to an opposite signal (informational)", ev.symbol)
        elif ev.kind == "tp" and ev.tp_number == 1:
            await engine.handle_tp1_hit(ev.symbol, source.name)
        elif ev.kind == "tp":
            logger.info(
                "Channel reported an intermediate target for %s: no action needed, "
                "the exchange already did the partial close through the pre-placed TP", ev.symbol,
            )
        elif ev.kind == "cancelled":
            await engine.handle_signal_cancelled(ev.symbol, source.name)
        elif ev.kind in ("all_targets", "closed_stoploss", "stop"):
            await engine.handle_position_closed(ev.symbol, source.name)
        # "entered" (price entered the zone) affects nothing, skipped silently

    async def process_message(event, edited: bool = False) -> None:
        text = event.message.raw_text or ""
        top_id = _topic_id(event)
        chat_sources = [s for s in sources if s.chat_id == event.chat_id]
        candidates = [s for s in chat_sources if s.topic_id is None or s.topic_id == top_id]

        # Observe-only sources: their own parser and journal, unrelated to trading.
        for source in [s for s in candidates if s.parser in OBSERVE_PARSERS]:
            if source.sender_id is not None and event.sender_id != source.sender_id:
                continue
            try:
                observer.handle(source.name, source.parser, event.message, edited, source.topic_id)
            except Exception as e:
                logger.warning("[%s] Observer error: %s", source.name, e)
        candidates = [s for s in candidates if s.parser not in OBSERVE_PARSERS]
        chat_sources = [s for s in chat_sources if s.parser not in OBSERVE_PARSERS]

        if not text:
            return

        if not candidates:
            # Diagnostics: looks like a signal but the topic does not match; this tells
            # "wrong topic" apart from "message never arrived". Everything else is skipped.
            if chat_sources and ("Signal ID:" in text or "#SIGNAL" in text):
                logger.info(
                    "Looks like a signal, but the topic does not match (top_id=%s, expected %s): %r",
                    top_id, [s.topic_id for s in chat_sources], text[:60].replace("\n", " "),
                )
            return

        # New signal: try the parser of each matching source.
        for source in candidates:
            signal = SIGNAL_PARSERS[source.parser](text)
            if signal:
                journal.log_signal(source.name, source.mode, signal)
                msg = event.message
                message_key = f"{event.chat_id}:{msg.id}"
                if source.mode == "trade":
                    # The age counts from the first publication. Counting from the edit would make
                    # an hours-old signal look fresh as soon as the channel touches the message.
                    received_at = msg.date.timestamp() if msg.date else None
                    await engine.handle_new_signal(signal, source.name, received_at, message_key)
                else:
                    engine.observe_signal(signal, source.name, message_key)
                return

        # Status message (the format is shared by channels; if several sources
        # share one topic, it is attributed to the first one).
        source = candidates[0]
        ev = parse_status_event(text)
        if ev is None:
            preview = text[:80].replace("\n", " ")
            logger.info("[%s] Message not recognized by any parser: %r", source.name, preview)
            return

        journal.log_status(source.name, source.mode, ev)
        if source.mode == "trade":
            await dispatch_status(source, ev)

    @client.on(events.NewMessage(chats=chat_ids))
    async def new_message_handler(event):
        await process_message(event)

    # A channel sometimes posts a message and then edits it (e.g. filling in
    # details); NewMessage does not catch that, so a separate event type is needed.
    @client.on(events.MessageEdited(chats=chat_ids))
    async def edited_message_handler(event):
        await process_message(event, edited=True)


async def run(cfg: Config, engine: TradeEngine, journal: SignalJournal) -> None:
    client = build_client(cfg)
    register_handlers(client, cfg, engine, journal)
    await client.start(phone=cfg.telegram_phone)
    for s in cfg.get_sources():
        logger.info("Source '%s': chat %s, topic %s, mode %s%s",
                    s.name, s.chat_id, s.topic_id, s.mode,
                    f", author {s.sender_id} only" if s.sender_id else "")
    logger.info("Listener started, waiting for signals...")
    await client.run_until_disconnected()
