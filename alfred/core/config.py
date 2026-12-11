"""
Alfred's settings file (alfred.toml).

Principles:
  * Secrets never live here. A key named password/token/secret/api_key, or a value that
    looks like a Telegram bot token, is rejected, so nobody commits one to GitHub by accident.
    Credentials come from environment variables.
  * Strict: unknown keys and wrong types are errors (with "did you mean ...?"), and ALL
    problems are reported together, not one per run.
  * Precedence: command-line flags > this file > built-in defaults.
  * Relative file paths in the file are relative to the file itself. Paths given on the
    command line are relative to where you run the command.
"""
from __future__ import annotations

import argparse
import difflib
import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import time
from typing import Any, Mapping

from alfred.core.interfaces import Autonomy

DEFAULT_CONFIG_NAME = "alfred.toml"
VOICE_MODES = ("mirror", "always", "never")
STT_DEVICES = ("auto", "cpu", "cuda")
ESCALATION_METHODS = ("ntfy",)
AUTONOMY_NAMES = tuple(a.value for a in Autonomy)

_SECRET_KEY = re.compile(r"(password|passwd|token|secret|api[_-]?key)", re.IGNORECASE)
_BOT_TOKEN_VALUE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
_ADDRESS = re.compile(r"^[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+$")
_DOMAIN_ENTRY = re.compile(r"^@[^@\s<>\"]+\.[^@\s<>\"]+$")
_HHMM = re.compile(r"^(\d{1,2}):(\d{2})$")
_DOMAIN_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


# --------------------------------------------------------------------------
# the settings themselves (defaults live here)
# --------------------------------------------------------------------------
@dataclass
class ModelSettings:
    name: str = "qwen3.8:27b"
    base_url: str = "http://localhost:11434/v1"


@dataclass
class AutonomySettings:
    default: Autonomy = Autonomy.ASK_EXTERNAL
    domains: dict[str, Autonomy] = field(default_factory=dict)


@dataclass
class LimitSettings:
    max_sends_per_hour: int = 5
    max_sends_per_day: int = 20
    never_email: list[str] = field(default_factory=list)
    approval_timeout_seconds: int = 300
    max_steps: int = 8


@dataclass
class EmailSettings:
    poll_interval_seconds: int = 300
    backlog: int = 0
    vip: list[str] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)
    quiet_hours: tuple[time, time] | None = None
    digest_at: time = time(8, 0)
    context: str = ""
    enable_replies: bool = False
    from_name: str = ""
    signature: str = ""


@dataclass
class TelegramSettings:
    drop_backlog_on_start: bool = True


@dataclass
class EscalationSettings:
    enabled: bool = False
    method: str = "ntfy"
    page_after_minutes: int = 5
    repeat_every_minutes: int = 2
    max_pages: int = 5
    max_pages_per_hour: int = 15
    max_pages_per_day: int = 40
    quiet_hours: tuple[time, time] | None = None
    message: str = "Alfred: you have an urgent message. Open Telegram."
    for_approvals: bool = False
    approval_page_after_minutes: int = 2
    approval_message: str = "Alfred needs your approval. Open Telegram."


@dataclass
class VoiceSettings:
    stt_model: str | None = None
    stt_device: str = "auto"
    stt_language: str | None = None
    tts_model: str | None = None
    replies: str = "mirror"


@dataclass
class PathSettings:
    state_file: str = "alfred_state.json"


@dataclass
class AlfredConfig:
    model: ModelSettings = field(default_factory=ModelSettings)
    autonomy: AutonomySettings = field(default_factory=AutonomySettings)
    limits: LimitSettings = field(default_factory=LimitSettings)
    email: EmailSettings = field(default_factory=EmailSettings)
    telegram: TelegramSettings = field(default_factory=TelegramSettings)
    escalation: EscalationSettings = field(default_factory=EscalationSettings)
    voice: VoiceSettings = field(default_factory=VoiceSettings)
    paths: PathSettings = field(default_factory=PathSettings)


@dataclass
class LoadedConfig:
    config: AlfredConfig
    path: str | None              # the file it came from; None = defaults + command-line flags only
    warnings: list[str]


class ConfigError(ValueError):
    def __init__(self, problems: list[str], source: str | None = None) -> None:
        self.problems = problems
        where = f" in {source}" if source else " in the settings"
        noun = "problem" if len(problems) == 1 else "problems"
        super().__init__(f"{len(problems)} {noun}{where}:\n" + "\n".join(f"  - {p}" for p in problems))


# --------------------------------------------------------------------------
# a small validating reader for TOML tables
# --------------------------------------------------------------------------
_MISSING = object()


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "true/false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "a table"
    return type(value).__name__


class _Table:
    def __init__(self, raw: Any, section: str, errors: list[str], overridden: frozenset[str]) -> None:
        self.section, self.errors, self.overridden = section, errors, overridden
        self.used: set[str] = set()
        if raw is not None and not isinstance(raw, dict):
            errors.append(f"[{section}]: must be a section, not {_kind(raw)}")
            raw = None
        self.raw: dict[str, Any] = raw or {}

    def _label(self) -> str:
        return f"[{self.section}]" if self.section else "top level"

    def fail(self, key: str, message: str) -> None:
        dotted = f"{self.section}.{key}" if self.section else key
        suffix = " (this value came from the command line)" if dotted in self.overridden else ""
        self.errors.append(f"{self._label()} {key}: {message}{suffix}")

    def _get(self, key: str) -> Any:
        self.used.add(key)
        return self.raw.get(key, _MISSING)

    # -- value readers ----------------------------------------------------
    def string(self, key: str, default: str = "", *, choices: tuple[str, ...] | None = None,
               max_len: int = 2000, single_line: bool = False, non_empty: bool = False) -> str:
        value = self._get(key)
        if value is _MISSING:
            return default
        if not isinstance(value, str):
            self.fail(key, f'must be text in quotes (got {_kind(value)})')
            return default
        value = value.strip()
        if non_empty and not value:
            self.fail(key, "must not be empty")
            return default
        if single_line and "\n" in value:
            self.fail(key, "must be a single line")
            return default
        if len(value) > max_len:
            self.fail(key, f"is too long ({len(value)} characters; the limit is {max_len})")
            return default
        if choices is not None:
            if value.lower() not in choices:
                self.fail(key, f"must be one of: {', '.join(choices)} (got {value!r})")
                return default
            return value.lower()
        return value

    def optional_string(self, key: str, max_len: int = 500) -> str | None:
        value = self.string(key, "", max_len=max_len, single_line=True)
        return value or None

    def integer(self, key: str, default: int, lo: int, hi: int) -> int:
        value = self._get(key)
        if value is _MISSING:
            return default
        if isinstance(value, bool) or not isinstance(value, int):
            self.fail(key, f"must be a whole number (got {_kind(value)})")
            return default
        if not lo <= value <= hi:
            self.fail(key, f"must be between {lo} and {hi} (got {value})")
            return default
        return value

    def boolean(self, key: str, default: bool) -> bool:
        value = self._get(key)
        if value is _MISSING:
            return default
        if not isinstance(value, bool):
            self.fail(key, f"must be true or false without quotes (got {_kind(value)})")
            return default
        return value

    def string_list(self, key: str, check: Any = None) -> list[str]:
        value = self._get(key)
        if value is _MISSING:
            return []
        if not isinstance(value, list):
            self.fail(key, f'must be a list like ["a", "b"] (got {_kind(value)})')
            return []
        out: list[str] = []
        for number, item in enumerate(value, 1):
            if not isinstance(item, str):
                self.fail(key, f"item {number} must be text in quotes (got {_kind(item)})")
                continue
            try:
                item = check(item) if check else item.strip()
            except ValueError as exc:
                self.fail(key, f"item {number} ({item!r}): {exc}")
                continue
            if item not in out:
                out.append(item)
        return out

    def time_of_day(self, key: str, default: time) -> time:
        value = self._get(key)
        if value is _MISSING:
            return default
        parsed = _parse_time(value)
        if parsed is None:
            self.fail(key, f'must be a time like "08:00" (got {value!r})')
            return default
        return parsed

    def quiet_hours(self, key: str) -> tuple[time, time] | None:
        value = self._get(key)
        if value is _MISSING or value == "":
            return None
        if isinstance(value, str) and value.count("-") == 1:
            parts: Any = [p.strip() for p in value.split("-")]
        elif isinstance(value, list) and len(value) == 2:
            parts = value
        else:
            self.fail(key, f'must look like "22:00-07:00" (got {value!r})')
            return None
        start, end = _parse_time(parts[0]), _parse_time(parts[1])
        if start is None or end is None:
            self.fail(key, f'must look like "22:00-07:00" (got {value!r})')
            return None
        if start == end:
            self.fail(key, "start and end are the same time, which would mean quiet all day or never")
            return None
        return start, end

    def table(self, key: str) -> "_Table":
        value = self._get(key)
        section = f"{self.section}.{key}" if self.section else key
        return _Table(None if value is _MISSING else value, section, self.errors, self.overridden)

    def finish(self) -> None:
        for key in self.raw:
            if key not in self.used and not _SECRET_KEY.search(str(key)):    # secrets already reported
                close = difflib.get_close_matches(key, sorted(self.used), n=1)
                hint = f"; did you mean {close[0]!r}?" if close else ""
                self.fail(key, f"not a known setting{hint}")


def _parse_time(value: Any) -> time | None:
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    if isinstance(value, str):
        match = _HHMM.match(value.strip())
        if match and int(match.group(1)) < 24 and int(match.group(2)) < 60:
            return time(int(match.group(1)), int(match.group(2)))
    return None


def _sender_entry(text: str) -> str:
    entry = text.strip().lower()
    if _ADDRESS.match(entry) or _DOMAIN_ENTRY.match(entry):
        return entry
    raise ValueError('use a full address ("sam@example.com") or a whole domain ("@example.com")')


def _scan_for_secrets(node: Any, path: str, errors: list[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            if _SECRET_KEY.search(str(key)):
                errors.append(f"{here}: secrets don't belong in this file, because it may end up on GitHub. "
                              "Use an environment variable instead (see alfred.toml.example).")
            else:
                _scan_for_secrets(value, here, errors)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _scan_for_secrets(value, f"{path}[{index}]", errors)
    elif isinstance(node, str) and _BOT_TOKEN_VALUE.search(node):
        errors.append(f"{path}: this looks like a Telegram bot token. Tokens belong in the "
                      "ALFRED_TELEGRAM_TOKEN environment variable, never in this file.")


_WINDOWS_PATH_HINT = (
    "contains a control character. In TOML, a backslash inside \"double quotes\" starts an escape "
    "(\\t becomes a tab). Write the path with forward slashes (C:/voices/a.onnx) or in 'single quotes'."
)


def _has_control_characters(text: str) -> bool:
    return any(ord(ch) < 32 for ch in text)


def _resolve(base_dir: str, path: str) -> str:
    path = os.path.expanduser(path)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(base_dir, path))


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------
def parse_config(
    raw: Mapping[str, Any], base_dir: str, overridden: frozenset[str] = frozenset()
) -> tuple[AlfredConfig, list[str]]:
    """Validate a settings dictionary. Returns (config, warnings); raises ConfigError."""
    errors: list[str] = []
    warnings: list[str] = []
    _scan_for_secrets(raw, "", errors)
    defaults = AlfredConfig()
    root = _Table(dict(raw), "", errors, overridden)

    t = root.table("model")
    model = ModelSettings(
        name=t.string("name", defaults.model.name, non_empty=True, single_line=True),
        base_url=t.string("base_url", defaults.model.base_url, non_empty=True, single_line=True),
    )
    if not model.base_url.startswith(("http://", "https://")):
        t.fail("base_url", f'must start with http:// or https:// (got {model.base_url!r})')
        model.base_url = defaults.model.base_url
    t.finish()

    t = root.table("autonomy")
    default_level = Autonomy(t.string("default", defaults.autonomy.default.value, choices=AUTONOMY_NAMES))
    domains: dict[str, Autonomy] = {}
    dt = t.table("domains")
    for key in list(dt.raw):
        if not _DOMAIN_NAME.match(key):
            dt.fail(key, "domain names use lowercase letters, digits and underscores, like email")
            dt.used.add(key)
            continue
        level = dt.string(key, "", choices=AUTONOMY_NAMES)
        if level:
            domains[key] = Autonomy(level)
    dt.finish()
    t.finish()
    autonomy = AutonomySettings(default_level, domains)

    t = root.table("limits")
    limits = LimitSettings(
        max_sends_per_hour=t.integer("max_sends_per_hour", defaults.limits.max_sends_per_hour, 0, 1000),
        max_sends_per_day=t.integer("max_sends_per_day", defaults.limits.max_sends_per_day, 0, 10000),
        never_email=t.string_list("never_email", _sender_entry),
        approval_timeout_seconds=t.integer("approval_timeout_seconds", defaults.limits.approval_timeout_seconds, 30, 86400),
        max_steps=t.integer("max_steps", defaults.limits.max_steps, 1, 30),
    )
    if limits.max_sends_per_hour > limits.max_sends_per_day:
        t.fail("max_sends_per_hour", f"({limits.max_sends_per_hour}) is higher than max_sends_per_day "
                                    f"({limits.max_sends_per_day}), so the daily limit would always win")
    t.finish()

    t = root.table("email")
    email = EmailSettings(
        poll_interval_seconds=t.integer("poll_interval_seconds", defaults.email.poll_interval_seconds, 10, 86400),
        backlog=t.integer("backlog", defaults.email.backlog, 0, 50),
        vip=t.string_list("vip", _sender_entry),
        ignore=t.string_list("ignore", _sender_entry),
        quiet_hours=t.quiet_hours("quiet_hours"),
        digest_at=t.time_of_day("digest_at", defaults.email.digest_at),
        context=t.string("context", "", max_len=2000),
        enable_replies=t.boolean("enable_replies", False),
        from_name=t.string("from_name", "", max_len=100, single_line=True),
        signature=t.string("signature", "", max_len=500),
    )
    t.finish()
    overlap = sorted(set(email.vip) & set(email.ignore))
    if overlap:
        warnings.append(f"email: {', '.join(overlap)} are in both vip and ignore; vip wins.")
    if email.quiet_hours and _inside(email.digest_at, email.quiet_hours):
        warnings.append("email: digest_at falls inside quiet_hours, so the digest will arrive when quiet hours end.")

    t = root.table("telegram")
    telegram = TelegramSettings(drop_backlog_on_start=t.boolean("drop_backlog_on_start", True))
    t.finish()

    t = root.table("escalation")
    d = defaults.escalation
    escalation = EscalationSettings(
        enabled=t.boolean("enabled", d.enabled),
        method=t.string("method", d.method, choices=ESCALATION_METHODS),
        page_after_minutes=t.integer("page_after_minutes", d.page_after_minutes, 1, 240),
        repeat_every_minutes=t.integer("repeat_every_minutes", d.repeat_every_minutes, 1, 60),
        max_pages=t.integer("max_pages", d.max_pages, 1, 20),
        max_pages_per_hour=t.integer("max_pages_per_hour", d.max_pages_per_hour, 1, 60),
        max_pages_per_day=t.integer("max_pages_per_day", d.max_pages_per_day, 1, 500),
        quiet_hours=t.quiet_hours("quiet_hours"),
        message=t.string("message", d.message, non_empty=True, single_line=True, max_len=200),
        for_approvals=t.boolean("for_approvals", d.for_approvals),
        approval_page_after_minutes=t.integer("approval_page_after_minutes", d.approval_page_after_minutes, 1, 60),
        approval_message=t.string("approval_message", d.approval_message, non_empty=True, single_line=True, max_len=200),
    )
    if escalation.max_pages_per_hour > escalation.max_pages_per_day:
        t.fail("max_pages_per_hour", f"({escalation.max_pages_per_hour}) is higher than max_pages_per_day "
                                     f"({escalation.max_pages_per_day}), so the daily limit would always win")
    if escalation.for_approvals and escalation.approval_page_after_minutes * 60 >= limits.approval_timeout_seconds:
        t.fail("approval_page_after_minutes",
               f"({escalation.approval_page_after_minutes} min) must be shorter than limits.approval_timeout_seconds "
               f"({limits.approval_timeout_seconds}s), or the approval expires before Alfred would ever alarm")
    t.finish()
    if escalation.enabled and escalation.quiet_hours is None:
        warnings.append("escalation: no quiet_hours are set, so Alfred may set off an alarm at any hour.")

    t = root.table("voice")
    tts = t.optional_string("tts_model")
    if tts and _has_control_characters(tts):
        t.fail("tts_model", _WINDOWS_PATH_HINT)
        tts = None
    voice = VoiceSettings(
        stt_model=t.optional_string("stt_model", 100),
        stt_device=t.string("stt_device", "auto", choices=STT_DEVICES),
        stt_language=t.optional_string("stt_language", 20),
        tts_model=_resolve(base_dir, tts) if tts else None,
        replies=t.string("replies", "mirror", choices=VOICE_MODES),
    )
    t.finish()

    t = root.table("paths")
    state = t.string("state_file", defaults.paths.state_file, non_empty=True, single_line=True)
    if _has_control_characters(state):
        t.fail("state_file", _WINDOWS_PATH_HINT)
        state = defaults.paths.state_file
    paths = PathSettings(_resolve(base_dir, state))
    t.finish()

    root.finish()
    if errors:
        raise ConfigError(errors)

    if autonomy.default in (Autonomy.ACT_THEN_TELL, Autonomy.FULL_AUTO):
        warnings.append(
            f"autonomy: with '{autonomy.default.value}', Alfred acts without asking only on tasks that never "
            "touched an email or web page. Anything involving email content (every reply) still asks."
        )
    return AlfredConfig(model, autonomy, limits, email, telegram, escalation, voice, paths), warnings


def _inside(moment: time, window: tuple[time, time]) -> bool:
    start, end = window
    return (start <= moment < end) if start <= end else (moment >= start or moment < end)


# --------------------------------------------------------------------------
# finding and loading the file
# --------------------------------------------------------------------------
def find_config_path(explicit: str | None, env: Mapping[str, str], cwd: str) -> str | None:
    """--config, then ALFRED_CONFIG, then ./alfred.toml. None means no file (defaults + flags)."""
    for source, candidate in (("--config", explicit), ("ALFRED_CONFIG", env.get("ALFRED_CONFIG"))):
        if candidate:
            path = os.path.abspath(os.path.join(cwd, os.path.expanduser(candidate)))
            if not os.path.isfile(path):
                raise ConfigError([f"{source}: no settings file at {path}"])
            return path
    path = os.path.join(cwd, DEFAULT_CONFIG_NAME)
    return path if os.path.isfile(path) else None


def _deep_merge(base: Mapping[str, Any], top: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in top.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(
    explicit: str | None = None,
    overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> LoadedConfig:
    """Raises ConfigError with every problem found."""
    env = os.environ if env is None else env
    cwd = cwd or os.getcwd()
    path = find_config_path(explicit, env, cwd)
    raw: dict[str, Any] = {}
    if path:
        try:
            with open(path, "rb") as handle:
                raw = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            hint = ""
            if "escape" in str(exc).lower() or "\\" in str(exc):
                hint = (" (A backslash inside \"double quotes\" starts an escape. For Windows paths use "
                        "forward slashes, like C:/voices/a.onnx, or 'single quotes'.)")
            raise ConfigError([f"this isn't valid TOML: {exc}{hint}"], path) from None
        except OSError as exc:
            raise ConfigError([f"the file couldn't be read ({exc.strerror})"], path) from None
    overrides = dict(overrides or {})
    overridden = frozenset(f"{section}.{key}" for section, values in overrides.items() for key in values)
    base_dir = os.path.dirname(path) if path else cwd
    try:
        config, warnings = parse_config(_deep_merge(raw, overrides), base_dir, overridden)
    except ConfigError as exc:
        raise ConfigError(exc.problems, path) from None
    return LoadedConfig(config, path, warnings)


# --------------------------------------------------------------------------
# command-line flags that override the file
# --------------------------------------------------------------------------
# (argparse destination, settings section, settings key)
_OVERRIDES = (
    ("model", "model", "name"), ("base_url", "model", "base_url"),
    ("autonomy", "autonomy", "default"),
    ("interval", "email", "poll_interval_seconds"), ("backlog", "email", "backlog"),
    ("vip", "email", "vip"), ("ignore", "email", "ignore"), ("quiet", "email", "quiet_hours"),
    ("digest_at", "email", "digest_at"), ("context", "email", "context"),
    ("enable_replies", "email", "enable_replies"), ("enable_escalation", "escalation", "enabled"),
    ("max_sends_per_hour", "limits", "max_sends_per_hour"), ("max_sends_per_day", "limits", "max_sends_per_day"),
    ("never_email", "limits", "never_email"),
    ("state", "paths", "state_file"),
    ("stt_model", "voice", "stt_model"), ("stt_device", "voice", "stt_device"),
    ("stt_language", "voice", "stt_language"), ("tts_model", "voice", "tts_model"),
    ("voice_replies", "voice", "replies"),
)
_PATH_FLAGS = {"state", "tts_model"}


def add_config_arguments(parser: argparse.ArgumentParser) -> None:
    """The shared flags. Anything you pass here replaces the same setting from the file."""
    g = parser.add_argument_group("settings file")
    g.add_argument("--config", help="path to a settings file (default: ./alfred.toml if it exists)")
    g.add_argument("--init-config", action="store_true", help="write a commented alfred.toml here and exit")
    g.add_argument("--check-config", action="store_true",
                   help="validate the settings and your setup, print the result, and exit")
    o = parser.add_argument_group("overrides (each replaces the same setting from the file)")
    o.add_argument("--model")
    o.add_argument("--base-url")
    o.add_argument("--autonomy", choices=AUTONOMY_NAMES)
    o.add_argument("--interval", type=int, help="seconds between inbox checks")
    o.add_argument("--backlog", type=int)
    o.add_argument("--vip", action="append", help='repeatable; "@corp.com" = a whole domain')
    o.add_argument("--ignore", action="append", help="repeatable")
    o.add_argument("--quiet", help="e.g. 22:00-07:00")
    o.add_argument("--digest-at", help="e.g. 08:00")
    o.add_argument("--context")
    o.add_argument("--enable-replies", action="store_true", default=None)
    o.add_argument("--enable-escalation", action="store_true", default=None,
                   help="set off a phone alarm when an urgent alert goes unseen")
    o.add_argument("--max-sends-per-hour", type=int)
    o.add_argument("--max-sends-per-day", type=int)
    o.add_argument("--never-email", action="append", help="repeatable; an address or @domain")
    o.add_argument("--state", help="state file path")
    o.add_argument("--stt-model")
    o.add_argument("--stt-device", choices=STT_DEVICES)
    o.add_argument("--stt-language")
    o.add_argument("--tts-model", help="path to a Piper .onnx voice")
    o.add_argument("--voice-replies", choices=VOICE_MODES)


def overrides_from_args(args: argparse.Namespace, cwd: str | None = None) -> dict[str, dict[str, Any]]:
    """Turn the flags that were actually given into a settings dictionary."""
    cwd = cwd or os.getcwd()
    out: dict[str, dict[str, Any]] = {}
    for dest, section, key in _OVERRIDES:
        value = getattr(args, dest, None)
        if value is None:
            continue
        if dest in _PATH_FLAGS:
            value = os.path.abspath(os.path.join(cwd, os.path.expanduser(value)))
        out.setdefault(section, {})[key] = value
    return out


# --------------------------------------------------------------------------
# the commented example file (also written by --init-config)
# --------------------------------------------------------------------------
EXAMPLE_CONFIG = r'''# Alfred settings.
# Create your own copy with:  py run_alfred.py --init-config      (writes alfred.toml here)
# Check it any time with:     py run_alfred.py --check-config
#
# PASSWORDS AND TOKENS DO NOT GO IN THIS FILE. Set them as environment variables instead:
#   ALFRED_IMAP_HOST / ALFRED_IMAP_USER / ALFRED_IMAP_PASSWORD       (your mailbox)
#   ALFRED_TELEGRAM_TOKEN / ALFRED_TELEGRAM_CHAT_ID                  (your Telegram bot)
#   optional: ALFRED_SMTP_HOST / ALFRED_SMTP_PORT / ALFRED_FROM_ADDRESS
#
# Command-line flags (py run_alfred.py --help) override this file; this file overrides the defaults.
# Relative file paths below are relative to this file.

[model]
name = "qwen3.8:27b"                     # any model your server offers; see: ollama list
base_url = "http://localhost:11434/v1"   # Ollama's default address

[autonomy]
# How much Alfred does without asking first:
#   ask_everything  approve every action, even reading
#   ask_external    reading and drafting are free; anything sent to other people asks first
#   act_then_tell   does it, then tells you
#   full_auto       does everything within the hard limits below
# NOTE: anything that involves email content (so every reply) is treated as untrusted and
# ALWAYS asks for your approval, whatever this is set to. That is deliberate.
default = "ask_external"

[autonomy.domains]
# Different rules for different kinds of tools. Built-in domains: email, general. For example:
# email = "ask_everything"

[limits]
max_sends_per_hour = 5
max_sends_per_day = 20
never_email = []                         # addresses or whole domains: ["boss@corp.example", "@competitor.example"]
approval_timeout_seconds = 300           # no answer within this time counts as "no"
max_steps = 8                            # tool calls Alfred may chain for one request

[email]
poll_interval_seconds = 300
backlog = 0                              # on the very first run, also triage this many existing unread emails
vip = []                                 # always tell me about these: ["boss@corp.example", "@school.edu"]
ignore = []                              # never bother me about these: ["@promo.example"]
# quiet_hours = "22:00-07:00"            # hold non-urgent notifications overnight
digest_at = "08:00"                      # when the daily digest of FYI emails arrives
context = ""                             # notes for the model, e.g. "I'm a student; class emails matter."
enable_replies = false                   # let Alfred reply to emails (you approve each one in Telegram)
from_name = ""                           # your name on replies
signature = ""                           # text under replies; use triple quotes for several lines

[telegram]
drop_backlog_on_start = true             # ignore messages sent while Alfred was switched off

[escalation]
# When an urgent alert goes unseen, set off a loud alarm on your phone through ntfy (free and
# open source; see the README). The alarm repeats until you tap "Got it" (or reply) in Telegram.
# Which topic/server to use goes in environment variables, not here:
#   ALFRED_NTFY_TOPIC (required) / ALFRED_NTFY_SERVER (default https://ntfy.sh) / ALFRED_NTFY_TOKEN (optional)
# Set it up and test it with: py alert_setup.py
enabled = false
method = "ntfy"
page_after_minutes = 5                   # alarm if the urgent alert hasn't been acknowledged by then
repeat_every_minutes = 2                 # then repeat this often...
max_pages = 5                            # ...up to this many alarms in total
max_pages_per_hour = 15                  # hard limits
max_pages_per_day = 40
# quiet_hours = "22:00-07:00"            # never set off alarms during these hours
message = "Alfred: you have an urgent message. Open Telegram."    # what the alarm says; keep it free of private details
for_approvals = false                    # also alarm when an approval request goes unanswered
approval_page_after_minutes = 2          # must be shorter than limits.approval_timeout_seconds
approval_message = "Alfred needs your approval. Open Telegram."

[voice]
# stt_model = "small"                    # understand voice notes (a faster-whisper model name)
stt_device = "auto"                      # auto | cpu | cuda   (use cpu if your GPU memory is full)
# stt_language = "en"
# tts_model = "voices/en_US-lessac-medium.onnx"   # speak replies with this Piper voice
#   (on Windows write paths with forward slashes, C:/voices/a.onnx, or in 'single quotes')
replies = "mirror"                       # mirror: voice note in, voice reply out | always | never

[paths]
state_file = "alfred_state.json"
'''
