"""
Build a reply from the original message. EVERY decision about who receives it is made
here, in code, from the original's headers. The model only supplies the words.

What this protects against:
  * Redirection: nothing in the message body, and nothing the model writes, can add or
    change a recipient. There is exactly one: the original sender.
  * Display-name tricks: only the real address is used, and the approval shows it.
  * Header injection: values are stripped of control characters, and the email library
    refuses newlines in headers anyway.
  * Reply loops and noise: automated mail, mailing lists and no-reply senders are refused.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
from hashlib import sha1
from typing import Any

from alfred.core.interfaces import ToolRejected

REPLY_MAX_CHARS = 2500       # small enough that the approval message can show every character
QUOTE_MAX_LINES = 30
REFERENCES_KEEP = 10

_ADDRESS = re.compile(r"^[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+$")
_MESSAGE_ID = re.compile(r"^<[^<>\s]+>$")
_BAD_BODY_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_AUTOMATED_LOCAL = re.compile(r"(no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer-daemon|postmaster)", re.I)
_AUTOMATED_EXACT = {"bounce", "bounces", "notification", "notifications"}


@dataclass(frozen=True)
class ReplyDraft:
    message: EmailMessage
    to: str
    to_name: str
    subject: str
    body: str                 # exactly the words the user approves
    notes: tuple[str, ...]
    original_id: str          # identifies the original email, to stop double replies


def _address(header: str) -> tuple[str, str]:
    name, addr = parseaddr(header or "")
    addr = addr.strip()
    return _CONTROL.sub(" ", name).strip(), addr if _ADDRESS.match(addr) else ""


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[1].lower()


def _is_automated_address(address: str) -> bool:
    local = address.split("@", 1)[0].lower()
    return bool(_AUTOMATED_LOCAL.search(local)) or local in _AUTOMATED_EXACT


def _clean_line(text: str, limit: int) -> str:
    return _CONTROL.sub(" ", text or "").strip()[:limit]


def _clean_body(body: str) -> str:
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ToolRejected("the reply is empty")
    if len(text) > REPLY_MAX_CHARS:
        raise ToolRejected(f"the reply is too long ({len(text)} characters; the limit is {REPLY_MAX_CHARS})")
    if _BAD_BODY_CHARS.search(text):
        raise ToolRejected("the reply contains control characters")
    return text


def _quote(original: str, sender_label: str, date: str) -> str:
    lines = (original or "").replace("\r\n", "\n").strip().splitlines()
    shown = [("> " + ln).rstrip() for ln in lines[:QUOTE_MAX_LINES]]
    if len(lines) > QUOTE_MAX_LINES:
        shown.append("> [quoted text shortened]")
    header = f"On {_clean_line(date, 80) or 'an earlier date'}, {_clean_line(sender_label, 100)} wrote:"
    return header + "\n" + "\n".join(shown)


def build_reply(
    context: dict[str, Any],
    body: str,
    from_address: str,
    from_name: str = "",
    signature: str = "",
) -> ReplyDraft:
    """Raises ToolRejected with a reason the model can understand."""
    text = _clean_body(body)

    auto = (context.get("auto_submitted") or "").strip().lower()
    if auto and auto != "no":
        raise ToolRejected("that email is an automated message; I don't reply to those")
    if (context.get("precedence") or "").strip().lower() in {"bulk", "list", "junk"}:
        raise ToolRejected("that email is bulk or mailing-list mail; I don't reply to those")
    if (context.get("list_id") or "").strip():
        raise ToolRejected("that email came from a mailing list; I don't reply to those")

    sender_name, sender = _address(context.get("from", ""))
    if not sender:
        raise ToolRejected("that email has no valid sender address to reply to")

    notes: list[str] = []
    recipient, recipient_name = sender, sender_name
    reply_to = (context.get("reply_to") or "").strip()
    if reply_to:
        candidates = [a for _, a in getaddresses([reply_to]) if a]
        if len(candidates) == 1 and _ADDRESS.match(candidates[0]) and _domain(candidates[0]) == _domain(sender):
            if candidates[0].lower() != sender.lower():
                recipient, recipient_name = candidates[0], ""
                notes.append(f"The sender asked for replies to go to {recipient}.")
        else:
            notes.append(
                f"The email's Reply-To ({_clean_line(reply_to, 80)}) was ignored because it doesn't "
                "match the sender's domain; the reply goes to the sender."
            )

    if recipient.lower() == from_address.lower():
        raise ToolRejected("that email is from your own address; I won't reply to myself")
    if _is_automated_address(recipient) or _is_automated_address(sender):
        raise ToolRejected("that email is from a no-reply address; replies would not be read")

    subject = _clean_line(context.get("subject", ""), 200) or "(no subject)"
    if not re.match(r"(?i)^re\s*:", subject):
        subject = "Re: " + subject

    message_id = (context.get("message_id") or "").strip()
    message_id = message_id if _MESSAGE_ID.match(message_id) else ""
    refs = [r for r in (context.get("references") or "").split() if _MESSAGE_ID.match(r)]
    if message_id:
        refs.append(message_id)

    full_text = text
    if signature.strip():
        full_text += "\n\n-- \n" + signature.strip()
    full_text += "\n\n" + _quote(context.get("body", ""), sender_name or sender, context.get("date", ""))

    msg = EmailMessage()
    try:
        msg["From"] = formataddr((_clean_line(from_name, 100), from_address))
        msg["To"] = recipient                      # the bare address: no display name to hide behind
        msg["Subject"] = subject
        if message_id:
            msg["In-Reply-To"] = message_id
        if refs:
            msg["References"] = " ".join(refs[-REFERENCES_KEEP:])
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=_domain(from_address))
        # Plain 7bit only when that is truly safe. Otherwise quoted-printable, which every mail
        # server accepts, instead of raw 8-bit text that some servers garble.
        safe = full_text.isascii() and max((len(l) for l in full_text.splitlines()), default=0) <= 900
        msg.set_content(full_text, cte="7bit" if safe else "quoted-printable")
    except ValueError:
        raise ToolRejected("I couldn't build a valid message from that email") from None

    original_id = message_id or "h:" + sha1(
        f"{context.get('from','')}|{context.get('subject','')}|{context.get('date','')}".encode()
    ).hexdigest()
    return ReplyDraft(msg, recipient, recipient_name, subject, text, tuple(notes), original_id)
