"""
Set up and test Alfred's phone alarms. Free and open source: they use ntfy (https://ntfy.sh).

    py alert_setup.py --new-topic    # makes a long random topic name and shows the setup steps
    py alert_setup.py                # sends ONE test alarm to your phone, then offers to clear it
    py alert_setup.py --show         # shows what an alarm looks like; sends nothing

HOW IT WORKS
  When an urgent alert in Telegram goes unseen, Alfred publishes a short alarm to a "topic". The
  ntfy app on your phone is subscribed to that topic and makes noise. Tapping "Got it" in Telegram
  (or replying) stops the alarms and clears them from your phone. Alarms never contain email
  content: only a message you wrote in alfred.toml.

SETUP (about five minutes)
  1. Run:  py alert_setup.py --new-topic    and keep the topic name it prints.
  2. Install the ntfy app (Android: Google Play or F-Droid; iPhone: App Store), tap +, and
     subscribe to that topic. If you host your own ntfy server, subscribe on that server.
  3. Make it loud.
       Android: in the app's notification settings, let the highest priority override Do Not
                Disturb and keep alerting (the exact names vary with the app version).
       iPhone:  add the ntfy app to your Focus / Do Not Disturb "Allowed Apps" so it isn't silenced.
  4. In PowerShell (this window only):
         $env:ALFRED_NTFY_TOPIC = "the-topic-you-got"
     Optional, if you host ntfy yourself:
         $env:ALFRED_NTFY_SERVER = "https://ntfy.example.com"
         $env:ALFRED_NTFY_TOKEN  = "tk_..."          # an access token, if your server needs one
  5. Run:  py alert_setup.py    and confirm the test alarm makes noise on your phone.
  6. In alfred.toml set [escalation] enabled = true, then run: py run_alfred.py --check-config

PRIVACY AND RELIABILITY
  On the public ntfy.sh server a topic name works like a password, so use the long random one.
  The public server also limits message rates and doesn't promise delivery. If you rely on this,
  hosting ntfy yourself is sturdier. iPhones need the public ntfy.sh server as a relay to wake the
  app even when you self-host (only the topic name goes through it, not message text).
"""
import argparse
import asyncio
import secrets

from alfred.alerts import PagerError
from alfred.alerts.ntfy import MIN_PUBLIC_TOPIC_LENGTH, NtfyConfig, NtfyPager

MESSAGE = "This is a test alarm from Alfred. If you can see this, alarms work."


def mask(topic: str) -> str:
    return topic[:4] + "*" * max(len(topic) - 4, 0)


async def main(args: argparse.Namespace) -> None:
    if args.new_topic:
        topic = "alfred-" + secrets.token_urlsafe(16)
        print(f"Your new topic (keep it private, it works like a password):\n\n    {topic}\n")
        print("Next: subscribe to it in the ntfy app, then in PowerShell run:")
        print(f'    $env:ALFRED_NTFY_TOPIC = "{topic}"')
        print("and then:  py alert_setup.py   to send a test alarm.")
        return
    try:
        config = NtfyConfig.from_env()
    except ValueError as exc:
        raise SystemExit(f"{exc}\n\nRun:  py alert_setup.py --new-topic   (and see the steps in --help)")
    if args.show:
        print(f"POST {config.server}/{mask(config.topic)}\n  Priority: 5 (maximum)\n  Title: Alfred\n  Body: {MESSAGE}")
        return
    print(f"About to send ONE test alarm to topic '{mask(config.topic)}' on {config.server}.")
    if input("Send it? [y/N] ").strip().lower() != "y":
        raise SystemExit("Cancelled. Nothing was sent.")
    pager = NtfyPager(config)
    try:
        handle = await pager.page(MESSAGE)
    except PagerError as exc:
        raise SystemExit(f"Alarm problem: {exc}")
    print("Sent. Check your phone: it should make noise and show the message.")
    input("Press Enter to clear the alarm from your phone... ")
    try:
        await pager.withdraw(handle)
        print("Asked ntfy to clear it. If it's still showing, dismiss it by hand and make sure your ntfy "
              "server is recent enough to support clearing.")
    except PagerError as exc:
        print(f"Couldn't clear it ({exc}). Dismiss it by hand.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--new-topic", action="store_true")
    ap.add_argument("--show", action="store_true")
    asyncio.run(main(ap.parse_args()))
