"""Reply-only email sending. Usage:

    from alfred.skills.email_reply import register, SmtpConfig, SendLimits
    register(registry, email_config, SmtpConfig.from_env(email_config), store)

Needs the same mailbox as alfred.skills.email_imap (to read the original) plus SMTP settings.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from alfred.core.state import StateStore
from alfred.skills.email_imap.client import EmailConfig, ImapClient
from alfred.skills.email_reply.smtp import SmtpAmbiguous, SmtpConfig, SmtpError, SmtpSender
from alfred.skills.email_reply.tool import ReplyTool, SendLimits

__all__ = ["register", "SmtpConfig", "SmtpSender", "SmtpError", "SmtpAmbiguous", "SendLimits"]


def register(
    registry: Any,
    email_config: EmailConfig,
    smtp_config: SmtpConfig,
    store: StateStore,
    limits: SendLimits | None = None,
    imap_connect: Callable[[EmailConfig], Any] | None = None,
    smtp_connect: Callable[[SmtpConfig], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> None:
    registry.register(
        ReplyTool(ImapClient(email_config, imap_connect), SmtpSender(smtp_config, smtp_connect),
                  smtp_config, store, limits, clock)
    )
