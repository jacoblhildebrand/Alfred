"""
Watch your real inbox with Alfred's triage. Read-only: nothing is sent, marked as read, moved
or deleted. Notifications print in this terminal (no Telegram needed).

    py run_monitor.py --once                  # one pass, then exit (try this first)
    py run_monitor.py                         # keep watching
    py run_monitor.py --digest-now --once     # also send the daily digest right now

Uses the same settings file and flags as run_alfred.py (see --help); only the email and model
settings matter here. Needs the ALFRED_IMAP_* environment variables (see check_email.py)
and a running Ollama.
"""
import argparse
import asyncio
import logging
from datetime import time

from alfred.channels.cli import CliChannel
from alfred.core.config import add_config_arguments
from alfred.core.state import StateStore
from alfred.providers.openai_compat import OpenAICompatProvider
from alfred.skills.email_imap import EmailConfig, ImapClient
from alfred.skills.email_imap.monitor import EmailMonitor
from alfred.skills.email_imap.triage import Triager
from alfred.wiring import load_settings_or_exit, monitor_config, triage_rules
from smoke_test import preflight


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--digest-now", action="store_true", help="ignore the digest time and quiet hours")
    add_config_arguments(ap)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    cfg = load_settings_or_exit(args).config
    try:
        email_config = EmailConfig.from_env()
    except ValueError as exc:
        raise SystemExit(f"{exc}\nSee check_email.py for how to set them.")
    preflight(cfg.model.base_url, cfg.model.name)

    config = monitor_config(cfg)
    if args.digest_now:
        config.digest_at, config.quiet_hours = time(0, 0), None
    monitor = EmailMonitor(
        ImapClient(email_config),
        Triager(OpenAICompatProvider(cfg.model.name, base_url=cfg.model.base_url), triage_rules(cfg)),
        CliChannel(), StateStore(cfg.paths.state_file), config,
    )

    async def run() -> None:
        if args.once:
            done = await monitor.poll_once()
            await monitor.maybe_send_digest()
            print(f"\nTriaged {len(done)} new email(s).")
        else:
            print(f"Watching {monitor.client.mailbox_id} every {config.poll_interval_s:.0f}s. Ctrl+C to stop.")
            await monitor.run_forever(asyncio.Event())

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
