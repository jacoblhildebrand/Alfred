"""
Run Alfred: watches your inbox and messages you on Telegram, answers questions about your
mail, and (if you turn it on) drafts replies that you approve before anything is sent.

    py run_alfred.py --init-config     # write a commented alfred.toml here, then edit it
    py run_alfred.py --check-config    # validate the settings and your setup, then exit
    py run_alfred.py                   # start (Ctrl+C to stop)

All the options live in alfred.toml (run --init-config to see them, with explanations).
Flags like --model or --autonomy override the file for one run; see --help.

Credentials are never kept in the settings file. Set them as environment variables:
    ALFRED_IMAP_HOST / ALFRED_IMAP_USER / ALFRED_IMAP_PASSWORD   (see check_email.py)
    ALFRED_TELEGRAM_TOKEN / ALFRED_TELEGRAM_CHAT_ID              (see telegram_setup.py)
    for phone alarms (optional):   ALFRED_NTFY_TOPIC [/ ALFRED_NTFY_SERVER / ALFRED_NTFY_TOKEN]   (see alert_setup.py)
and have Ollama running with your model pulled.

Privacy: Telegram bot chats are not end-to-end encrypted. Notifications contain the sender,
subject and a short summary of each email, and they pass through Telegram's servers.
"""
import argparse
import asyncio
import logging

from alfred.app import serve_chat
from alfred.channels.telegram import TelegramChannel, TelegramError
from alfred.core.audit import InMemoryAuditLog
from alfred.core.config import AlfredConfig, add_config_arguments
from alfred.core.interfaces import Urgency
from alfred.core.orchestrator import Orchestrator
from alfred.core.policy import DefaultPolicyEngine
from alfred.core.registry import Registry
from alfred.core.state import StateStore
from alfred.providers.openai_compat import OpenAICompatProvider
from alfred.skills.email_imap import EmailConfig, ImapClient, register
from alfred.skills.email_imap.monitor import EmailMonitor
from alfred.skills.email_imap.triage import Triager
from alfred.skills.email_reply import register as register_reply
from alfred.speech import SpeechError
from alfred.wiring import (
    load_settings_or_exit,
    make_escalation,
    make_voice,
    monitor_config,
    orchestrator_config,
    send_limits,
    smtp_config,
    telegram_config,
    triage_rules,
    unknown_domains,
)
from smoke_test import preflight


async def run(cfg: AlfredConfig, email_config: EmailConfig) -> None:
    channel = TelegramChannel(telegram_config(cfg))
    try:
        print(f"Telegram OK (@{await channel.verify()}).")
    except TelegramError as exc:
        raise SystemExit(f"Telegram problem: {exc}")

    stt, tts = make_voice(cfg)
    try:
        for engine in (stt, tts):
            if engine is not None:
                print("Loading speech models (the first time can take a while)...")
                await engine.warmup()
    except SpeechError as exc:
        raise SystemExit(f"Speech problem: {exc}")

    provider = OpenAICompatProvider(cfg.model.name, base_url=cfg.model.base_url)
    store = StateStore(cfg.paths.state_file)
    service_channel, escalator = channel, None        # what the rest of Alfred talks through
    if cfg.escalation.enabled:
        try:
            service_channel, escalator = make_escalation(cfg, channel, store)
        except ValueError as exc:
            raise SystemExit(f"Can't enable escalation: {exc} (see alert_setup.py)")
        c = cfg.escalation
        print(f"Escalation enabled: an unseen urgent alert sets off a phone alarm after {c.page_after_minutes} min "
              f"(repeating every {c.repeat_every_minutes} min, at most {c.max_pages} times).")
    registry = Registry()
    register(registry, email_config)
    if cfg.email.enable_replies:
        try:
            smtp = smtp_config(cfg, email_config)
        except ValueError as exc:
            raise SystemExit(f"Can't enable replies: {exc}")
        register_reply(registry, email_config, smtp, store, send_limits(cfg))
        limits = send_limits(cfg)
        print(f"Replies enabled (from {smtp.from_address}, via {smtp.host}). "
              f"Limits: {limits.per_hour}/hour, {limits.per_day}/day.")
    for domain in unknown_domains(cfg, registry):
        print(f"Note: [autonomy.domains] {domain} doesn't match any tool "
              f"(known: {', '.join(sorted({s.domain for s in registry.specs()}))}).")

    orchestrator = Orchestrator(provider, service_channel, registry, DefaultPolicyEngine(), InMemoryAuditLog(),
                                orchestrator_config(cfg))
    client = ImapClient(email_config)
    monitor = EmailMonitor(client, Triager(provider, triage_rules(cfg)), service_channel, store,
                           monitor_config(cfg))

    stop = asyncio.Event()
    print(f"Watching {client.mailbox_id}. Message your bot on Telegram any time. Ctrl+C to stop.")
    await channel.send_text(f"Alfred is online and watching {client.mailbox_id}.", Urgency.LOW)
    try:
        await asyncio.gather(monitor.run_forever(stop),
                             serve_chat(service_channel, orchestrator, stt, tts, cfg.voice.replies))
    finally:
        stop.set()
        if escalator is not None:
            await escalator.close()
        await channel.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    add_config_arguments(ap)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    loaded = load_settings_or_exit(args)          # also handles --init-config and --check-config
    cfg = loaded.config
    try:
        email_config = EmailConfig.from_env()
        telegram_config(cfg)
    except ValueError as exc:
        raise SystemExit(f"{exc}\n\nSee check_email.py and telegram_setup.py for how to set these.")
    preflight(cfg.model.base_url, cfg.model.name)
    try:
        asyncio.run(run(cfg, email_config))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
