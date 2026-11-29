"""
Set up and test Alfred's Telegram channel.

STEP 1 - make a bot (2 minutes, on your phone or desktop Telegram)
  1. Open a chat with @BotFather and send /newbot. Pick a name and a username.
  2. BotFather replies with a token like 123456:ABC-DEF... Keep it secret: anyone
     with it can control your bot.
  3. In PowerShell (this window only):
         $env:ALFRED_TELEGRAM_TOKEN = "paste-token-here"

STEP 2 - find your chat id
         py telegram_setup.py
     Then open your new bot in Telegram and send it any message. This script prints
     who messaged it. Check that the NAME IS YOU, then set:
         $env:ALFRED_TELEGRAM_CHAT_ID = "the number it printed"

STEP 3 - test it
         py telegram_setup.py --test
     You should get a test message, then a message with Approve / Deny / Edit buttons.
"""
import argparse
import asyncio
import os

from alfred.channels.telegram import TelegramChannel, TelegramConfig, TelegramError
from alfred.core.interfaces import ApprovalRequest, ToolCall, Urgency


async def find_chat_id() -> None:
    token = os.environ.get("ALFRED_TELEGRAM_TOKEN")
    if not token:
        raise SystemExit("ALFRED_TELEGRAM_TOKEN is not set.\n" + __doc__)
    channel = TelegramChannel(TelegramConfig(token=token, chat_id=0))
    try:
        print(f"Token OK. Your bot is @{await channel.verify()}")
        print("Now open it in Telegram and send it any message (for example: hi).")
        print("Waiting up to 2 minutes...")
        found = await channel.discover_chat(120)
    finally:
        await channel.close()
    if not found:
        raise SystemExit("No message arrived. Make sure you messaged the right bot, then run this again.")
    who = f"{found['first_name']} (@{found['username']})" if found["username"] else found["first_name"]
    print(f"\nMessage received from: {who}")
    print(f"Chat id: {found['chat_id']}")
    print("\nIf that name is you, set it with:")
    print(f'    $env:ALFRED_TELEGRAM_CHAT_ID = "{found["chat_id"]}"')
    print("If it is NOT you, someone else found your bot. Run /revoke with @BotFather and start again.")


async def test_channel() -> None:
    config = TelegramConfig.from_env()
    async with TelegramChannel(config) as channel:
        print(f"Token OK. Your bot is @{await channel.verify()}")
        await channel.send_text("Alfred test: if you can read this, sending works.", Urgency.NORMAL)
        print("Sent a test message. Now sending an approval request; tap a button in Telegram (90s)...")
        request = ApprovalRequest(
            "test0001",
            'email.send({"to": "sam@example.com", "body": "I can\'t make Thursday."}) | '
            "needs approval: EXTERNAL exceeds the ask_external ceiling",
            ToolCall("email.send", {}),
        )
        try:
            answer = await asyncio.wait_for(channel.request_approval(request), 90)
        except asyncio.TimeoutError:
            print("No answer in 90 seconds. The message should now show that it expired.")
            return
        print(f"You chose: {answer}")
        await channel.send_text(f"Alfred test complete. I received: {answer}", Urgency.LOW)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--test", action="store_true", help="send a test message and an approval request")
    args = ap.parse_args()
    try:
        asyncio.run(test_channel() if args.test else find_chat_id())
    except ValueError as exc:
        raise SystemExit(f"{exc}\n\n{__doc__}")
    except TelegramError as exc:
        raise SystemExit(f"Telegram problem: {exc}")


if __name__ == "__main__":
    main()
