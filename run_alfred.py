"""
Run Alfred: watches your inbox and messages you on Telegram, and answers your
questions about your mail. Read-only: Alfred cannot send, delete or change anything yet.

    py run_alfred.py                    # start (Ctrl+C to stop)
    py run_alfred.py --backlog 3        # on the very first run, also triage your 3 newest unread emails
    py run_alfred.py --stt-model small --tts-model C:\\voices\\en_US-lessac-medium.onnx
                                        # + understand voice notes and answer them out loud

Needs, in the same PowerShell window:
    ALFRED_IMAP_HOST / ALFRED_IMAP_USER / ALFRED_IMAP_PASSWORD   (see check_email.py)
    ALFRED_TELEGRAM_TOKEN / ALFRED_TELEGRAM_CHAT_ID              (see telegram_setup.py)
and a running Ollama with your model pulled.

Rules for what interrupts you:
    --vip boss@corp.com        always tell me about this sender (repeatable; "@corp.com" = whole domain)
    --ignore @promo.example    never bother me about this sender (repeatable)
    --quiet 22:00-07:00        hold non-urgent notifications overnight
    --context "I'm a student; emails about classes and deadlines matter"

Voice (optional; see requirements-voice.txt and voice_check.py to try it first):
    --stt-model small          understand voice notes (faster-whisper model: tiny, base, small, medium...)
    --stt-device cpu           run speech recognition on the CPU if your GPU memory is full (auto|cpu|cuda)
    --stt-language en          skip language detection
    --tts-model PATH.onnx      answer out loud with this Piper voice
    --voice-replies mirror     mirror (default): voice note -> voice reply; always; never

Privacy: Telegram bot chats are not end-to-end encrypted. Notifications contain the
sender, subject and a short summary of each email, and they pass through Telegram's servers.
"""
import argparse
import asyncio
import logging
from datetime import time

from alfred.app import VOICE_MODES, serve_chat
from alfred.channels.telegram import TelegramChannel, TelegramConfig, TelegramError
from alfred.core.audit import InMemoryAuditLog
from alfred.core.interfaces import Autonomy, Urgency
from alfred.core.orchestrator import Orchestrator, OrchestratorConfig
from alfred.core.policy import DefaultPolicyEngine
from alfred.core.registry import Registry
from alfred.core.state import StateStore
from alfred.providers.openai_compat import OpenAICompatProvider
from alfred.skills.email_imap import EmailConfig, ImapClient, register
from alfred.skills.email_imap.monitor import EmailMonitor, MonitorConfig
from alfred.skills.email_imap.triage import TriageRules, Triager
from alfred.speech import SpeechError
from smoke_test import preflight


def hhmm(text: str) -> time:
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


async def run(args: argparse.Namespace, email_config: EmailConfig, tg_config: TelegramConfig) -> None:
    channel = TelegramChannel(tg_config)
    try:
        print(f"Telegram OK (@{await channel.verify()}).")
    except TelegramError as exc:
        raise SystemExit(f"Telegram problem: {exc}")

    stt = tts = None
    if args.stt_model:
        from alfred.speech.stt_whisper import WhisperSTT
        stt = WhisperSTT(args.stt_model, device=args.stt_device, language=args.stt_language)
    if args.tts_model:
        from alfred.speech.encode import OpusEncodingTTS
        from alfred.speech.tts_piper import PiperTTS
        tts = OpusEncodingTTS(PiperTTS(args.tts_model))
    try:
        for engine in (stt, tts):
            if engine is not None:
                print("Loading speech models (the first time can take a while)...")
                await engine.warmup()
    except SpeechError as exc:
        raise SystemExit(f"Speech problem: {exc}")

    provider = OpenAICompatProvider(args.model, base_url=args.base_url)
    registry = Registry()
    register(registry, email_config)
    orchestrator = Orchestrator(
        provider, channel, registry, DefaultPolicyEngine(), InMemoryAuditLog(),
        OrchestratorConfig(autonomy=Autonomy(args.autonomy)),
    )

    quiet = None
    if args.quiet:
        start, end = args.quiet.split("-")
        quiet = (hhmm(start), hhmm(end))
    client = ImapClient(email_config)
    monitor = EmailMonitor(
        client,
        Triager(provider, TriageRules(set(args.vip), set(args.ignore), args.context)),
        channel, StateStore(args.state),
        MonitorConfig(poll_interval_s=args.interval, first_run_backlog=args.backlog,
                      quiet_hours=quiet, digest_at=hhmm(args.digest_at)),
    )

    stop = asyncio.Event()
    print(f"Watching {client.mailbox_id}. Message your bot on Telegram any time. Ctrl+C to stop.")
    await channel.send_text(f"Alfred is online and watching {client.mailbox_id}.", Urgency.LOW)
    try:
        await asyncio.gather(monitor.run_forever(stop), serve_chat(channel, orchestrator, stt, tts, args.voice_replies))
    finally:
        stop.set()
        await channel.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--model", default="qwen3.8:27b")
    ap.add_argument("--base-url", default="http://localhost:11434/v1")
    ap.add_argument("--autonomy", choices=[a.value for a in Autonomy], default=Autonomy.ASK_EXTERNAL.value)
    ap.add_argument("--interval", type=float, default=300.0, help="seconds between inbox checks")
    ap.add_argument("--backlog", type=int, default=0)
    ap.add_argument("--vip", action="append", default=[])
    ap.add_argument("--ignore", action="append", default=[])
    ap.add_argument("--quiet", help="e.g. 22:00-07:00")
    ap.add_argument("--digest-at", default="08:00")
    ap.add_argument("--context", default="")
    ap.add_argument("--state", default="alfred_state.json")
    ap.add_argument("--stt-model", help="faster-whisper model name, e.g. small (enables voice notes)")
    ap.add_argument("--stt-device", default="auto", choices=["auto", "cpu", "cuda"])
    ap.add_argument("--stt-language", default=None)
    ap.add_argument("--tts-model", help="path to a Piper .onnx voice (enables spoken replies)")
    ap.add_argument("--voice-replies", default="mirror", choices=VOICE_MODES)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        email_config = EmailConfig.from_env()
        tg_config = TelegramConfig.from_env()
    except ValueError as exc:
        raise SystemExit(f"{exc}\n\nSee check_email.py and telegram_setup.py for how to set these.")
    preflight(args.base_url, args.model)
    try:
        asyncio.run(run(args, email_config, tg_config))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
