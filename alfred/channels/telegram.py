"""
Telegram channel (Bot API, standard library only).

Security model: the bot is reachable by anyone who finds its username, so
EVERY update is checked against the owner's chat id. Messages and button
presses from anyone else are ignored silently (logged by id only, never by
content). Approval buttons can only be pressed by the owner, only once, and
only while the request is still pending.

Behaviours worth knowing:
  * Plain text only (no parse_mode) and link previews off, so email content
    can't inject formatting, and Telegram won't fetch attacker URLs for previews.
  * Urgency.LOW is delivered silently (no sound); NORMAL and URGENT notify.
  * Approvals use inline buttons. When a request times out or is answered, the
    message is edited and its buttons removed, so a late tap can't be mistaken
    for an answer.
  * Messages sent to the bot while Alfred was offline are discarded on start
    (configurable), so stale commands never run late.
  * Network trouble in the polling loop backs off and retries; a rejected bot
    token stops it with a clear log line.
  * The bot token never appears in error messages or logs.

Privacy note: bot chats are NOT end-to-end encrypted. Anything Alfred sends
(sender, subject, summary of your email) passes through Telegram's servers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Mapping

from alfred.core.interfaces import ApprovalRequest, Inbound, Urgency
from alfred.core.threads import run_blocking as _blocking

log = logging.getLogger("alfred.telegram")

MAX_MESSAGE_CHARS = 4096
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024        # Bot API download limit
_STOP = object()

_VOICE_ROUTES = {
    "audio/ogg": ("sendVoice", "voice", "voice.ogg"),
    "audio/opus": ("sendVoice", "voice", "voice.ogg"),
    "audio/mpeg": ("sendAudio", "audio", "audio.mp3"),
    "audio/mp4": ("sendAudio", "audio", "audio.m4a"),
    "audio/x-m4a": ("sendAudio", "audio", "audio.m4a"),
    "audio/wav": ("sendDocument", "document", "audio.wav"),
    "audio/x-wav": ("sendDocument", "document", "audio.wav"),
}


class TelegramError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


@dataclass
class TelegramConfig:
    token: str = field(repr=False)
    chat_id: int
    api_base: str = "https://api.telegram.org"
    poll_timeout_s: int = 25            # long-poll length; also the worst-case wait on shutdown
    retry_base_s: float = 1.0           # first retry delay after a network error (doubles, max 60s)
    drop_backlog_on_start: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "TelegramConfig":
        env = os.environ if env is None else env
        missing = [n for n in ("ALFRED_TELEGRAM_TOKEN", "ALFRED_TELEGRAM_CHAT_ID") if not env.get(n)]
        if missing:
            raise ValueError("Missing environment variables: " + ", ".join(missing))
        try:
            chat_id = int(env["ALFRED_TELEGRAM_CHAT_ID"])
        except ValueError:
            raise ValueError("ALFRED_TELEGRAM_CHAT_ID must be a number (run telegram_setup.py to find it)")
        return cls(token=env["ALFRED_TELEGRAM_TOKEN"], chat_id=chat_id)


@dataclass
class _Pending:
    future: asyncio.Future
    message_id: int | None
    text: str
    options: tuple[str, ...]


class _Ack:
    """Returned to callers of send_acknowledgeable: becomes set when the user acknowledges."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def set(self) -> None:
        self._event.set()

    @property
    def acknowledged(self) -> bool:
        return self._event.is_set()

    async def wait(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._event.wait(), max(timeout, 0.0))
            return True
        except asyncio.TimeoutError:
            return False


@dataclass
class _PendingAck:
    ack: _Ack
    message_id: int | None
    text: str
    created: float


ACK_FORGET_AFTER_S = 24 * 3600


def _chunks(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split on line boundaries where possible; ''.join(chunks) == text."""
    if not text.strip():
        return []
    out: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                out.append(current)
                current = ""
            out.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            out.append(current)
            current = line
        else:
            current += line
    if current:
        out.append(current)
    return out


class TelegramChannel:
    name = "telegram"

    def __init__(self, config: TelegramConfig) -> None:
        self._cfg = config
        self._offset: int | None = None
        self._task: asyncio.Task | None = None
        self._inbox: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._pending: dict[str, _Pending] = {}
        self._acks: dict[str, _PendingAck] = {}
        self._closing = False

    async def __aenter__(self) -> "TelegramChannel":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # ------------------------------------------------------------------
    # low-level HTTP (blocking; always called through _blocking)
    # ------------------------------------------------------------------
    def _redact(self, text: str) -> str:
        return text.replace(self._cfg.token, "<token>")

    def _request(self, method: str, body: bytes, content_type: str, timeout: float) -> Any:
        url = f"{self._cfg.api_base}/bot{self._cfg.token}/{method}"
        request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    payload = json.loads(response.read())
            except urllib.error.HTTPError as exc:
                try:
                    payload = json.loads(exc.read())
                except ValueError:
                    payload = {}
                finally:
                    exc.close()
                retry = (payload.get("parameters") or {}).get("retry_after")
                if exc.code == 429 and attempt == 1:
                    time.sleep(min(float(retry or 1), 30.0))
                    continue
                description = payload.get("description") or f"HTTP {exc.code}"
                raise TelegramError(self._redact(f"{method}: {description}"), exc.code, retry) from None
            except (urllib.error.URLError, OSError, ValueError) as exc:
                raise TelegramError(self._redact(f"{method}: network error ({type(exc).__name__})")) from None
            if not payload.get("ok"):
                raise TelegramError(f"{method}: {payload.get('description')}", payload.get("error_code"))
            return payload["result"]
        raise TelegramError(f"{method}: rate limited")   # pragma: no cover

    def _api(self, method: str, params: dict[str, Any], timeout: float = 15.0) -> Any:
        return self._request(method, json.dumps(params).encode(), "application/json", timeout)

    def _upload(self, method: str, fields: dict[str, str], file_field: str, filename: str,
                data: bytes, mime: str) -> Any:
        boundary = uuid.uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, v in fields.items()
        ]
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'.encode() + data + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        return self._request(method, b"".join(parts), f"multipart/form-data; boundary={boundary}", 60.0)

    def _download(self, file_path: str) -> bytes:
        url = f"{self._cfg.api_base}/file/bot{self._cfg.token}/{file_path}"
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read(MAX_DOWNLOAD_BYTES + 1)
        except (urllib.error.URLError, OSError) as exc:
            raise TelegramError(self._redact(f"download failed ({type(exc).__name__})")) from None
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise TelegramError("file is too large to download")
        return data

    async def _call(self, method: str, params: dict[str, Any], timeout: float = 15.0) -> Any:
        return await _blocking(self._api, method, params, timeout)

    async def _safe_call(self, method: str, params: dict[str, Any]) -> None:
        try:
            await self._call(method, params)
        except Exception as exc:
            log.warning("telegram %s failed: %s", method, exc)

    # ------------------------------------------------------------------
    # Channel interface
    # ------------------------------------------------------------------
    async def verify(self) -> str:
        """Check the token. Returns the bot's username; raises TelegramError if rejected."""
        me = await self._call("getMe", {})
        return str(me.get("username", ""))

    async def send_text(self, text: str, urgency: Urgency = Urgency.NORMAL) -> None:
        for chunk in _chunks(text):
            await self._call("sendMessage", {
                "chat_id": self._cfg.chat_id,
                "text": chunk,
                "disable_notification": urgency is Urgency.LOW,
                "link_preview_options": {"is_disabled": True},
            })

    async def send_voice(self, audio: bytes, mime: str) -> None:
        base = mime.split(";")[0].strip().lower()
        method, field_name, filename = _VOICE_ROUTES.get(base, ("sendDocument", "document", "audio.bin"))
        await _blocking(self._upload, method, {"chat_id": str(self._cfg.chat_id)}, field_name,
                        filename, audio, base or "application/octet-stream")

    async def send_acknowledgeable(self, text: str, urgency: Urgency = Urgency.URGENT) -> _Ack:
        """Send a message with a "Got it" button. The returned object's wait() is True once you
        press the button OR send anything to the bot (replying proves you've seen it)."""
        await self._ensure_started()
        chunks = _chunks(text) or ["(empty message)"]
        for chunk in chunks[:-1]:
            await self._call("sendMessage", {
                "chat_id": self._cfg.chat_id, "text": chunk, "link_preview_options": {"is_disabled": True},
            })
        ack_id = uuid.uuid4().hex[:8]
        pending = _PendingAck(_Ack(), None, chunks[-1], time.monotonic())
        self._acks[ack_id] = pending                    # registered first, so no tap can be missed
        self._forget_old_acks()
        try:
            sent = await self._call("sendMessage", {
                "chat_id": self._cfg.chat_id, "text": chunks[-1],
                "disable_notification": urgency is Urgency.LOW,
                "link_preview_options": {"is_disabled": True},
                "reply_markup": {"inline_keyboard": [[{"text": "Got it", "callback_data": f"ack:{ack_id}"}]]},
            })
        except Exception:
            self._acks.pop(ack_id, None)
            raise
        pending.message_id = sent["message_id"]
        return pending.ack

    def _forget_old_acks(self) -> None:
        now = time.monotonic()
        for key in [k for k, p in self._acks.items() if now - p.created > ACK_FORGET_AFTER_S]:
            del self._acks[key]

    async def _ack_all(self, why: str) -> None:
        """Anything from the owner proves they are present: acknowledge every open alert."""
        pending, self._acks = list(self._acks.values()), {}
        for item in pending:
            item.ack.set()
            await self._finish(item.message_id, item.text, f"Acknowledged ({why}).")

    async def _on_ack_button(self, query: dict[str, Any], message: dict[str, Any], ack_id: str) -> None:
        pending = self._acks.pop(ack_id, None)
        if pending is None:
            await self._safe_call("answerCallbackQuery",
                                  {"callback_query_id": query.get("id"), "text": "Already handled."})
            if message.get("message_id"):
                await self._finish(message["message_id"], str(message.get("text", "")), "Acknowledged.")
            return
        pending.ack.set()
        await self._safe_call("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Noted."})
        await self._finish(pending.message_id or message.get("message_id"), pending.text, "Acknowledged.")
        await self._ack_all("you tapped Got it")        # one tap also covers any other open alerts

    async def request_approval(self, req: ApprovalRequest) -> str:
        await self._ensure_started()
        text = "Approval needed\n\n" + req.summary[:3500]
        keyboard = {"inline_keyboard": [[
            {"text": option, "callback_data": f"{req.id}:{i}"} for i, option in enumerate(req.options)
        ]]}
        pending = _Pending(asyncio.get_running_loop().create_future(), None, text, tuple(req.options))
        self._pending[req.id] = pending      # registered before sending, so no tap can be missed
        try:
            sent = await self._call("sendMessage", {
                "chat_id": self._cfg.chat_id, "text": text, "reply_markup": keyboard,
                "link_preview_options": {"is_disabled": True},
            })
            pending.message_id = sent["message_id"]
            return await pending.future
        except asyncio.CancelledError:
            if pending.message_id is not None:
                await self._finish(pending.message_id, text, "No answer in time. The action was NOT taken.")
            raise
        finally:
            self._pending.pop(req.id, None)

    async def incoming(self) -> AsyncIterator[Inbound]:
        await self._ensure_started()
        while True:
            item = await self._inbox.get()
            if item is _STOP:
                return
            yield item

    async def close(self) -> None:
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        for pending in self._pending.values():
            pending.future.cancel()
        try:
            self._inbox.put_nowait(_STOP)
        except asyncio.QueueFull:
            pass

    async def discover_chat(self, timeout_s: float = 120.0) -> dict[str, Any] | None:
        """Setup helper: wait for someone to message the bot and report who they are.
        Not owner-checked on purpose (the owner id isn't known yet): the person
        running setup must confirm the name matches themselves."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        offset: int | None = None
        while loop.time() < deadline:
            params: dict[str, Any] = {"timeout": min(10, self._cfg.poll_timeout_s), "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            for update in await self._call("getUpdates", params, 25.0):
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                if chat.get("type") == "private":
                    sender = message.get("from") or {}
                    return {"chat_id": chat["id"], "first_name": sender.get("first_name", ""),
                            "username": sender.get("username", "")}
        return None

    # ------------------------------------------------------------------
    # polling and dispatch
    # ------------------------------------------------------------------
    async def _ensure_started(self) -> None:
        if self._task is None and not self._closing:
            self._task = asyncio.create_task(self._poll_loop())

    async def _poll_loop(self) -> None:
        if self._cfg.drop_backlog_on_start:
            try:
                latest = await self._call("getUpdates", {"offset": -1, "timeout": 0})
                if latest:
                    self._offset = latest[-1]["update_id"] + 1
            except Exception as exc:
                log.warning("could not skip the offline backlog: %s", exc)
        delay = self._cfg.retry_base_s
        while not self._closing:
            params: dict[str, Any] = {
                "timeout": self._cfg.poll_timeout_s,
                "allowed_updates": ["message", "callback_query"],
            }
            if self._offset is not None:
                params["offset"] = self._offset
            try:
                updates = await self._call("getUpdates", params, self._cfg.poll_timeout_s + 10)
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                if exc.status in (401, 404):
                    log.error("Telegram rejected the bot token; stopping. Check ALFRED_TELEGRAM_TOKEN.")
                    self._inbox.put_nowait(_STOP)
                    return
                if exc.status == 409:
                    log.error("Another program is polling this bot (is a second Alfred running?)")
                else:
                    log.warning("telegram polling problem: %s", exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
                continue
            delay = self._cfg.retry_base_s
            for update in updates:
                self._offset = max(self._offset or 0, update["update_id"] + 1)
                try:
                    await self._dispatch(update)
                except Exception:
                    log.exception("could not handle a Telegram update; skipping it")

    async def _dispatch(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            await self._on_callback(update["callback_query"])
        elif "message" in update:
            await self._on_message(update["message"])

    def _enqueue(self, inbound: Inbound) -> None:
        try:
            self._inbox.put_nowait(inbound)
        except asyncio.QueueFull:
            log.warning("inbox full; dropping a message")

    async def _on_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        owner = self._cfg.chat_id
        if chat.get("type") != "private" or chat.get("id") != owner or sender.get("id") != owner:
            log.warning("ignored a message from unauthorized user id %s", sender.get("id"))
            return
        await self._ack_all("you replied")
        if isinstance(message.get("text"), str):
            self._enqueue(Inbound(text=message["text"]))
        elif isinstance(message.get("voice"), dict):
            voice = message["voice"]
            if (voice.get("file_size") or 0) > MAX_DOWNLOAD_BYTES:
                await self._safe_send("That voice note is too large for me to download (20 MB limit).")
                return
            try:
                info = await self._call("getFile", {"file_id": voice["file_id"]})
                audio = await _blocking(self._download, info["file_path"])
            except Exception as exc:
                log.warning("voice note download failed: %s", exc)
                await self._safe_send("I couldn't download your voice note. Please try again.")
                return
            self._enqueue(Inbound(audio=audio, audio_mime=voice.get("mime_type") or "audio/ogg"))

    async def _on_callback(self, query: dict[str, Any]) -> None:
        message = query.get("message") or {}
        owner = self._cfg.chat_id
        if (query.get("from") or {}).get("id") != owner or (message.get("chat") or {}).get("id") != owner:
            log.warning("ignored a button press from unauthorized user id %s", (query.get("from") or {}).get("id"))
            return
        data = str(query.get("data", ""))
        if data.startswith("ack:"):
            await self._on_ack_button(query, message, data[4:])
            return
        await self._ack_all("you answered a request")
        req_id, _, index = data.partition(":")
        pending = self._pending.get(req_id)
        option = None
        if pending and not pending.future.done() and index.isdigit() and int(index) < len(pending.options):
            option = pending.options[int(index)]
        if option is None:
            await self._safe_call("answerCallbackQuery",
                                  {"callback_query_id": query.get("id"), "text": "This request has expired."})
            if message.get("message_id"):
                await self._finish(message["message_id"], str(message.get("text", "")), "Expired.")
            return
        pending.future.set_result(option)
        await self._safe_call("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": option})
        await self._finish(pending.message_id or message.get("message_id"), pending.text, f"Decision: {option}")

    async def _finish(self, message_id: int | None, text: str, note: str) -> None:
        """Rewrite an approval message and (by omitting reply_markup) remove its buttons."""
        if message_id is None:
            return
        await self._safe_call("editMessageText", {
            "chat_id": self._cfg.chat_id, "message_id": message_id, "text": f"{text}\n\n{note}",
        })

    async def _safe_send(self, text: str) -> None:
        try:
            await self.send_text(text)
        except Exception as exc:
            log.warning("could not send message: %s", exc)
