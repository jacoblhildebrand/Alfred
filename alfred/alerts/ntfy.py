"""
Alarms through ntfy (https://ntfy.sh): free, open source, works on Android and iPhone.

  * Alfred publishes a short, fixed message at maximum priority to a topic you subscribe to
    in the ntfy app. On Android you can let that priority ring through Do Not Disturb.
  * Nothing from your email ever goes into an alarm; the text is a message YOU wrote.
  * On the public ntfy.sh server a topic name works like a password: anyone who knows it can
    read it and post to it. Use a long random one (alert_setup.py makes one), or self-host
    ntfy and use an access token.
  * The public server limits message rates and does not promise delivery; for something you
    depend on, self-hosting is the sturdier choice. Alfred keeps its own limits well below.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Mapping

from alfred.alerts import PagerError
from alfred.core.threads import run_blocking

PUBLIC_SERVER = "https://ntfy.sh"
MAX_MESSAGE_CHARS = 200
MIN_PUBLIC_TOPIC_LENGTH = 16

_TOPIC = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HANDLE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")


def _is_local_host(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


@dataclass
class NtfyConfig:
    topic: str
    server: str = PUBLIC_SERVER
    token: str | None = field(default=None, repr=False)
    timeout_s: float = 10.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "NtfyConfig":
        env = os.environ if env is None else env
        topic = (env.get("ALFRED_NTFY_TOPIC") or "").strip()
        if not topic:
            raise ValueError("Missing environment variable: ALFRED_NTFY_TOPIC (run alert_setup.py --new-topic)")
        if not _TOPIC.match(topic):
            raise ValueError("ALFRED_NTFY_TOPIC may only use letters, digits, _ and - (up to 64 characters)")
        server = (env.get("ALFRED_NTFY_SERVER") or PUBLIC_SERVER).strip().rstrip("/")
        parsed = urllib.parse.urlparse(server)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path not in ("", "/"):
            raise ValueError("ALFRED_NTFY_SERVER must be a plain address like https://ntfy.example.com")
        if parsed.scheme == "http" and not _is_local_host(parsed.hostname):
            raise ValueError("ALFRED_NTFY_SERVER must use https:// unless it is on your own network")
        if server == PUBLIC_SERVER and len(topic) < MIN_PUBLIC_TOPIC_LENGTH:
            raise ValueError(
                "On the public ntfy.sh server a short topic is guessable, and anyone who guesses it can read "
                f"your alarms. Use at least {MIN_PUBLIC_TOPIC_LENGTH} random characters (alert_setup.py --new-topic)."
            )
        return cls(topic=topic, server=server, token=(env.get("ALFRED_NTFY_TOKEN") or None))


class NtfyPager:
    def __init__(self, config: NtfyConfig) -> None:
        self._cfg = config
        self._topic_url = f"{config.server}/{urllib.parse.quote(config.topic, safe='')}"

    def _redact(self, text: str) -> str:
        return text.replace(self._cfg.token, "<token>") if self._cfg.token else text

    def _request(self, method: str, url: str, body: bytes | None = None,
                 headers: dict[str, str] | None = None) -> dict:
        all_headers = dict(headers or {})
        if self._cfg.token:
            all_headers["Authorization"] = f"Bearer {self._cfg.token}"
        request = urllib.request.Request(url, data=body, method=method, headers=all_headers)
        try:
            with urllib.request.urlopen(request, timeout=self._cfg.timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            exc.close()                       # release the connection; we only need the status
            if exc.code in (401, 403):
                raise PagerError("The ntfy server refused the request. Check ALFRED_NTFY_TOKEN and the topic's access settings.") from None
            if exc.code == 429:
                raise PagerError("The ntfy server's rate limit was hit. The public server limits how many alarms you can send; "
                                 "hosting ntfy yourself removes that.") from None
            raise PagerError(f"The ntfy server returned an error (HTTP {exc.code}).") from None
        except (urllib.error.URLError, OSError) as exc:
            raise PagerError(self._redact(f"I couldn't reach the ntfy server ({type(exc).__name__}).")) from None
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    def _publish(self, message: str) -> str:
        text = _UNSAFE.sub(" ", message).strip()[:MAX_MESSAGE_CHARS]
        if not text:
            raise PagerError("there is nothing to say in the alarm")
        reply = self._request("POST", self._topic_url, text.encode("utf-8"), {
            "Priority": "5", "Title": "Alfred", "Tags": "rotating_light",
            "Content-Type": "text/plain; charset=utf-8",
        })
        handle = reply.get("id")
        if not isinstance(handle, str) or not _HANDLE.match(handle):
            raise PagerError("The ntfy server's reply didn't include a message id.")
        return handle

    def _delete(self, handle: str) -> None:
        if not _HANDLE.match(handle or ""):
            raise PagerError("that isn't a valid alarm handle")
        self._request("DELETE", f"{self._topic_url}/{handle}")

    # -- Pager --------------------------------------------------------------------
    async def page(self, message: str) -> str:
        return await run_blocking(self._publish, message)

    async def withdraw(self, handle: str) -> None:
        await run_blocking(self._delete, handle)
