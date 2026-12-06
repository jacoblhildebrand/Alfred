"""
The email.reply tool.

The model supplies two things: which email (uid) and the words (body). Everything else
(recipient, subject, threading headers) is worked out in code by compose.build_reply.

What you approve is what is sent: prepare() builds the complete message once, shows you
its recipient, subject and full text, and keeps it; run() sends that very object. If the
prepared message is missing or expired, nothing is sent.

Hard limits, enforced here and not by the model: sends per hour and per day, and never
two replies to the same email.
"""
from __future__ import annotations

import imaplib
import time
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Callable

from alfred.core.interfaces import Prepared, RiskTier, ToolRejected, ToolResult, ToolSpec
from alfred.core.state import StateStore
from alfred.core.threads import run_blocking
from alfred.skills.email_imap.client import ImapClient, MailError
from alfred.skills.email_reply.compose import REPLY_MAX_CHARS, ReplyDraft, build_reply
from alfred.skills.email_reply.smtp import SmtpAmbiguous, SmtpConfig, SmtpError, SmtpSender

PREPARED_TTL_S = 3600.0
MAX_PREPARED = 20


@dataclass
class SendLimits:
    per_hour: int = 5
    per_day: int = 20


def _key(uid: str, body: str) -> str:
    return sha256(f"{uid}\0{body}".encode()).hexdigest()


def format_summary(draft: ReplyDraft) -> str:
    who = f"{draft.to_name} <{draft.to}>" if draft.to_name else draft.to
    lines = [f"Reply to {who}", f"To: {draft.to}", f"Subject: {draft.subject}"]
    lines += [f"Note: {note}" for note in draft.notes[:2]]
    lines += ["", draft.body, "", "(Your reply is followed by a quote of the original email.)"]
    return "\n".join(lines)


class ReplyTool:
    def __init__(
        self,
        imap: ImapClient,
        sender: SmtpSender,
        config: SmtpConfig,
        store: StateStore,
        limits: SendLimits | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._imap, self._sender, self._cfg = imap, sender, config
        self._store = store
        self._limits = limits or SendLimits()
        self._clock = clock
        self._prepared: dict[str, tuple[ReplyDraft, float]] = {}
        self.spec = ToolSpec(
            name="email.reply",
            description=(
                "Reply to an email you have read, by its uid. The reply goes ONLY to the person who "
                "sent that email: Alfred chooses the address, never you, and the original is quoted "
                "below your text. Write only the body of the reply (no subject line, no recipient, "
                "no signature). The user always sees the exact message and must approve it before "
                "anything is sent. If they ask for changes, call this tool again with the new text."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "uid": {"type": "string", "description": "The uid of the email being answered."},
                    "body": {"type": "string",
                             "description": f"The reply text, plain text, at most {REPLY_MAX_CHARS} characters."},
                },
                "required": ["uid", "body"],
            },
            risk=RiskTier.EXTERNAL,
            domain="email",
        )

    # ------------------------------------------------------------------
    def _check_limits(self) -> None:
        now = self._clock()
        if self._store.sends_since(now - 3600) >= self._limits.per_hour:
            raise ToolRejected(f"the sending limit was reached ({self._limits.per_hour} per hour); try again later")
        if self._store.sends_since(now - 86400) >= self._limits.per_day:
            raise ToolRejected(f"the daily sending limit was reached ({self._limits.per_day} per day)")

    def _check_not_already_replied(self, draft: ReplyDraft) -> None:
        if self._store.replied_at(draft.original_id) is not None:
            raise ToolRejected(
                "a reply to that email was already sent through Alfred. "
                "For anything further, the user can write it in their own mail app"
            )

    def _forget_old(self) -> None:
        now = self._clock()
        for key in [k for k, (_, made) in self._prepared.items() if now - made > PREPARED_TTL_S]:
            del self._prepared[key]
        while len(self._prepared) > MAX_PREPARED:
            del self._prepared[next(iter(self._prepared))]

    # ------------------------------------------------------------------
    async def prepare(self, arguments: dict[str, Any]) -> Prepared:
        uid, body = str(arguments["uid"]).strip(), str(arguments["body"])
        self._check_limits()
        try:
            context = await run_blocking(self._imap.reply_context, uid)
        except MailError as exc:
            raise ToolRejected(f"I couldn't open that email ({exc})") from None
        except (imaplib.IMAP4.error, OSError):
            raise ToolRejected("I couldn't reach the mailbox to prepare the reply") from None
        draft = build_reply(context, body, self._cfg.from_address, self._cfg.from_name, self._cfg.signature)
        self._check_not_already_replied(draft)
        self._forget_old()
        self._prepared[_key(uid, body)] = (draft, self._clock())
        return Prepared(format_summary(draft), {"to": draft.to})

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        entry = self._prepared.pop(_key(str(arguments["uid"]).strip(), str(arguments["body"])), None)
        if entry is None or self._clock() - entry[1] > PREPARED_TTL_S:
            return ToolResult(False, error="the prepared reply expired or is missing; nothing was sent. "
                                           "Ask me to prepare it again.")
        draft = entry[0]
        try:
            self._check_limits()
            self._check_not_already_replied(draft)
        except ToolRejected as exc:
            return ToolResult(False, error=f"{exc}; nothing was sent")
        try:
            await run_blocking(self._sender.send, draft.message, draft.to)
        except SmtpAmbiguous as exc:
            self._record(draft)            # count it: a retry must not risk a duplicate
            return ToolResult(False, error=str(exc))
        except SmtpError as exc:
            return ToolResult(False, error=f"{exc} Nothing was sent.")
        self._record(draft)
        return ToolResult(True, data=f"Reply sent to {draft.to}.")

    def _record(self, draft: ReplyDraft) -> None:
        now = self._clock()
        self._store.record_send(now)
        self._store.record_reply(draft.original_id, now)
        self._store.save()
