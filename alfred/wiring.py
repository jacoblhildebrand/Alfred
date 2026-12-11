"""Turns validated settings into the objects Alfred runs on, and checks the setup around them."""
from __future__ import annotations

import importlib.util
import os
import sys
from typing import Any, Mapping

from alfred.alerts.escalator import EscalatingChannel, EscalationPolicy, Escalator
from alfred.alerts.ntfy import NtfyConfig, NtfyPager
from alfred.channels.telegram import TelegramConfig
from alfred.core.config import (
    DEFAULT_CONFIG_NAME,
    EXAMPLE_CONFIG,
    AlfredConfig,
    ConfigError,
    LoadedConfig,
    load_config,
    overrides_from_args,
)
from alfred.core.orchestrator import OrchestratorConfig
from alfred.skills.email_imap import EmailConfig
from alfred.skills.email_imap.monitor import MonitorConfig
from alfred.skills.email_imap.triage import TriageRules
from alfred.skills.email_reply import SendLimits, SmtpConfig
from alfred.speech.encode import ffmpeg_path


# -- builders ----------------------------------------------------------------
def orchestrator_config(cfg: AlfredConfig) -> OrchestratorConfig:
    return OrchestratorConfig(
        autonomy=cfg.autonomy.default,
        domain_overrides=dict(cfg.autonomy.domains),
        blocked_targets=set(cfg.limits.never_email),
        max_steps=cfg.limits.max_steps,
        approval_timeout_s=float(cfg.limits.approval_timeout_seconds),
    )


def monitor_config(cfg: AlfredConfig) -> MonitorConfig:
    e = cfg.email
    return MonitorConfig(
        poll_interval_s=float(e.poll_interval_seconds),
        first_run_backlog=e.backlog,
        quiet_hours=e.quiet_hours,
        digest_at=e.digest_at,
    )


def triage_rules(cfg: AlfredConfig) -> TriageRules:
    return TriageRules(set(cfg.email.vip), set(cfg.email.ignore), cfg.email.context)


def send_limits(cfg: AlfredConfig) -> SendLimits:
    return SendLimits(cfg.limits.max_sends_per_hour, cfg.limits.max_sends_per_day)


def telegram_config(cfg: AlfredConfig, env: Mapping[str, str] | None = None) -> TelegramConfig:
    telegram = TelegramConfig.from_env(env)
    telegram.drop_backlog_on_start = cfg.telegram.drop_backlog_on_start
    return telegram


def smtp_config(cfg: AlfredConfig, email_config: EmailConfig, env: Mapping[str, str] | None = None) -> SmtpConfig:
    smtp = SmtpConfig.from_env(email_config, env)
    if cfg.email.from_name:                       # the settings file wins over the environment
        smtp.from_name = cfg.email.from_name
    if cfg.email.signature:
        smtp.signature = cfg.email.signature
    return smtp


def escalation_policy(cfg: AlfredConfig) -> EscalationPolicy:
    e = cfg.escalation
    return EscalationPolicy(
        page_after_s=e.page_after_minutes * 60.0,
        repeat_every_s=e.repeat_every_minutes * 60.0,
        max_pages=e.max_pages,
        max_per_hour=e.max_pages_per_hour,
        max_per_day=e.max_pages_per_day,
        quiet_hours=e.quiet_hours,
        message=e.message,
        for_approvals=e.for_approvals,
        approval_page_after_s=e.approval_page_after_minutes * 60.0,
        approval_message=e.approval_message,
    )


def ntfy_config(env: Mapping[str, str] | None = None) -> NtfyConfig:
    return NtfyConfig.from_env(env)


def make_escalation(
    cfg: AlfredConfig, channel: Any, store: Any, env: Mapping[str, str] | None = None, pager: Any = None
) -> tuple[Any, Escalator | None]:
    """(the channel the rest of Alfred should use, the escalator or None). With escalation off,
    the channel comes back untouched. Raises ValueError if the ntfy settings are incomplete."""
    if not cfg.escalation.enabled:
        return channel, None
    pager = pager or NtfyPager(ntfy_config(env))
    escalator = Escalator(channel, pager, escalation_policy(cfg), store)
    return EscalatingChannel(channel, escalator), escalator


def make_voice(cfg: AlfredConfig) -> tuple[Any, Any]:
    """(speech-to-text, text-to-speech); either may be None. Models load later, on warmup()."""
    stt = tts = None
    v = cfg.voice
    if v.stt_model:
        from alfred.speech.stt_whisper import WhisperSTT
        stt = WhisperSTT(v.stt_model, device=v.stt_device, language=v.stt_language)
    if v.tts_model:
        from alfred.speech.encode import OpusEncodingTTS
        from alfred.speech.tts_piper import PiperTTS
        tts = OpusEncodingTTS(PiperTTS(v.tts_model))
    return stt, tts


def unknown_domains(cfg: AlfredConfig, registry: Any) -> list[str]:
    """Autonomy domain overrides that match no registered tool (probably a typo)."""
    known = {spec.domain for spec in registry.specs()}
    return sorted(d for d in cfg.autonomy.domains if d not in known)


# -- reporting ---------------------------------------------------------------
def describe(cfg: AlfredConfig, path: str | None) -> str:
    e, v, lim = cfg.email, cfg.voice, cfg.limits
    overrides = ", ".join(f"{k}={a.value}" for k, a in sorted(cfg.autonomy.domains.items()))
    quiet = f"{e.quiet_hours[0]:%H:%M}-{e.quiet_hours[1]:%H:%M}" if e.quiet_hours else "none"
    lines = [
        f"Settings file: {path or 'none (built-in defaults plus command-line flags)'}",
        f"Model: {cfg.model.name} at {cfg.model.base_url}",
        f"Autonomy: {cfg.autonomy.default.value}" + (f" (overrides: {overrides})" if overrides else ""),
        f"Email: checked every {e.poll_interval_seconds}s; {len(e.vip)} VIP and {len(e.ignore)} ignored "
        f"senders; quiet hours: {quiet}; daily digest at {e.digest_at:%H:%M}",
    ]
    if e.enable_replies:
        never = ", ".join(lim.never_email) or "no one listed"
        lines.append(f"Replies: ENABLED. At most {lim.max_sends_per_hour}/hour and {lim.max_sends_per_day}/day; "
                     f"never email: {never}. You approve every reply.")
    else:
        lines.append("Replies: disabled (Alfred only reads mail)")
    c = cfg.escalation
    if c.enabled:
        quiet_pages = f"{c.quiet_hours[0]:%H:%M}-{c.quiet_hours[1]:%H:%M}" if c.quiet_hours else "none"
        lines.append(
            f"Escalation: ENABLED ({c.method}). If an urgent alert isn't acknowledged within {c.page_after_minutes} min, "
            f"an alarm goes to your phone, repeating every {c.repeat_every_minutes} min up to {c.max_pages} times; "
            f"at most {c.max_pages_per_hour}/hour and {c.max_pages_per_day}/day; quiet hours: {quiet_pages}; "
            f"approvals: {'also' if c.for_approvals else 'no'}"
        )
    else:
        lines.append("Escalation: off (urgent alerts only reach you in Telegram)")
    lines.append(
        "Voice: "
        + (f"voice notes understood with '{v.stt_model}' ({v.stt_device})" if v.stt_model else "voice notes off")
        + "; "
        + (f"spoken replies with {os.path.basename(v.tts_model)} ({v.replies})" if v.tts_model else "spoken replies off")
    )
    lines.append(f"State file: {cfg.paths.state_file}")
    return "\n".join(lines)


def check_setup(cfg: AlfredConfig, env: Mapping[str, str] | None = None) -> list[str]:
    """Things outside the settings file that would stop Alfred from working. Empty = all good."""
    env = os.environ if env is None else env
    problems: list[str] = []
    email_config = None
    try:
        email_config = EmailConfig.from_env(env)
    except ValueError as exc:
        problems.append(f"Mailbox login: {exc} (see check_email.py)")
    try:
        TelegramConfig.from_env(env)
    except ValueError as exc:
        problems.append(f"Telegram: {exc} (see telegram_setup.py)")
    if cfg.email.enable_replies and email_config is not None:
        try:
            smtp_config(cfg, email_config, env)
        except ValueError as exc:
            problems.append(f"Replies: {exc}")

    if cfg.escalation.enabled:
        try:
            ntfy_config(env)
        except ValueError as exc:
            problems.append(f"Escalation: {exc}")

    v = cfg.voice
    if v.stt_model and importlib.util.find_spec("faster_whisper") is None:
        problems.append("Voice: stt_model is set but faster-whisper isn't installed "
                        "(py -m pip install -r requirements-voice.txt)")
    if v.tts_model:
        if not os.path.isfile(v.tts_model):
            problems.append(f"Voice: tts_model file not found: {v.tts_model}")
        elif not os.path.isfile(v.tts_model + ".json"):
            problems.append(f"Voice: the voice's config file is missing; it must sit next to the model as "
                            f"{os.path.basename(v.tts_model)}.json")
        if importlib.util.find_spec("piper") is None:
            problems.append("Voice: tts_model is set but piper-tts isn't installed "
                            "(py -m pip install -r requirements-voice.txt)")
    if (v.stt_model or v.tts_model) and not ffmpeg_path():
        problems.append("Voice: ffmpeg wasn't found (winget install Gyan.FFmpeg). Voice notes may not decode, "
                        "and spoken replies would be sent as WAV files instead of voice bubbles.")

    folder = os.path.dirname(cfg.paths.state_file) or "."
    if not os.path.isdir(folder):
        problems.append(f"State file: the folder doesn't exist: {folder}")
    elif not os.access(folder, os.W_OK):
        problems.append(f"State file: Alfred can't write to {folder}")
    return problems


# -- command-line helpers shared by the run scripts ---------------------------
def write_example_config(directory: str) -> str:
    path = os.path.join(directory, DEFAULT_CONFIG_NAME)
    if os.path.exists(path):
        raise FileExistsError(path)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(EXAMPLE_CONFIG)
    return path


def load_settings_or_exit(args: Any) -> LoadedConfig:
    """Handles --init-config and --check-config; prints every config problem and exits on error."""
    if getattr(args, "init_config", False):
        try:
            path = write_example_config(os.getcwd())
        except FileExistsError as exc:
            raise SystemExit(f"{exc.args[0]} already exists; I won't overwrite it.")
        print(f"Wrote {path}\nEdit it, then run: py run_alfred.py --check-config")
        raise SystemExit(0)
    try:
        loaded = load_config(args.config, overrides_from_args(args))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(2)
    if getattr(args, "check_config", False):
        print(describe(loaded.config, loaded.path))
        for warning in loaded.warnings:
            print(f"Note: {warning}")
        problems = check_setup(loaded.config)
        if problems:
            print("\nSetup problems:")
            for problem in problems:
                print(f"  - {problem}")
            raise SystemExit(1)
        print("\nEverything looks good.")
        raise SystemExit(0)
    for warning in loaded.warnings:
        print(f"Note: {warning}")
    return loaded
