"""
One-off utility: lists your chats with their IDs and, for the chosen
chat, lists its topics (if it is a forum with topics) with their IDs.

Usage:
    python get_chat_ids.py

On the first run Telethon asks for a login code sent to your Telegram app.
This is the same account that the bot will use to listen to the channel.
"""
import asyncio
import os

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.tl.functions.channels import GetForumTopicsRequest

load_dotenv()

API_ID = int(os.getenv("TELEGRAM_API_ID", "0"))
API_HASH = os.getenv("TELEGRAM_API_HASH", "")
PHONE = os.getenv("TELEGRAM_PHONE", "")


async def main():
    client = TelegramClient("signal_bot_session", API_ID, API_HASH)
    await client.start(phone=PHONE)

    print("\n=== Your chats ===")
    dialogs = await client.get_dialogs()
    for i, d in enumerate(dialogs):
        print(f"{i:3d}. {d.name!r:40s}  id={d.id}")

    choice = input("\nEnter the number of the chat from the list above (or press Enter to exit): ").strip()
    if not choice:
        await client.disconnect()
        return

    dialog = dialogs[int(choice)]
    print(f"\nSelected chat ID: {dialog.id}")
    print("Put this value into .env as TELEGRAM_CHANNEL_ID")

    try:
        topics = await client(GetForumTopicsRequest(
            channel=dialog.entity, offset_date=None, offset_id=0, offset_topic=0, limit=100
        ))
        if topics.topics:
            print("\n=== Topics of this forum ===")
            for t in topics.topics:
                print(f"  id={t.id:6d}  title={t.title!r}")
            print("\nPut the ID of the topic you need into .env as TELEGRAM_TOPIC_ID")
        else:
            print("\nThis is not a forum with topics (or it has none): TELEGRAM_TOPIC_ID can stay empty.")
    except Exception:
        print("\nThis is not a forum with topics: TELEGRAM_TOPIC_ID can stay empty.")

    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
