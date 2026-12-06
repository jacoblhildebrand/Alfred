"""
SMTP sending, standard library only.

  * TLS is always used (implicit TLS on port 465, STARTTLS otherwise) with normal
    certificate checking.
  * The envelope recipient list is exactly the one address the caller passes, whatever
    headers the message has, so a stray Cc/Bcc can never add recipients.
  * Errors are summarised in plain words. Credentials never appear in them.
  * If the connection fails AFTER the message may have been handed over (timeout,
    dropped connection), the error says so, so a retry doesn't send it twice.
"""
from __future__ import annotations

import os
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Callable, Mapping

from alfred.skills.email_imap.client import EmailConfig

_KNOWN_SERVERS = {
    "imap.gmail.com": ("smtp.gmail.com", 465),
    "imap.mail.yahoo.com": ("smtp.mail.yahoo.com", 465),
    "imap.fastmail.com": ("smtp.fastmail.com", 465),
}
_ADDRESS = re.compile(r"^[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+$")


class SmtpError(RuntimeError):
    """A sending problem with a message that is safe to show the user."""


class SmtpAmbiguous(SmtpError):
    """The message may or may not have been delivered."""


@dataclass
class SmtpConfig:
    host: str
    username: str
    password: str = field(repr=False)
    from_address: str = ""
    port: int = 465
    from_name: str = ""
    signature: str = ""
    timeout_s: float = 30.0

    @classmethod
    def from_env(cls, imap: EmailConfig, env: Mapping[str, str] | None = None) -> "SmtpConfig":
        """Defaults come from the IMAP settings, so most people set nothing extra."""
        env = os.environ if env is None else env
        known_host, known_port = _KNOWN_SERVERS.get(imap.host.lower(), (None, None))
        derived = ("smtp." + imap.host[5:]) if imap.host.lower().startswith("imap.") else None
        host = env.get("ALFRED_SMTP_HOST") or known_host or derived
        if not host:
            raise ValueError(
                f"Can't work out the SMTP (sending) server for {imap.host}. "
                "Set ALFRED_SMTP_HOST (and ALFRED_SMTP_PORT if it isn't 465)."
            )
        port = int(env["ALFRED_SMTP_PORT"]) if env.get("ALFRED_SMTP_PORT") else (known_port or 465)
        from_address = env.get("ALFRED_FROM_ADDRESS") or (imap.username if "@" in imap.username else "")
        if not _ADDRESS.match(from_address):
            raise ValueError("Set ALFRED_FROM_ADDRESS to the address replies should be sent from.")
        return cls(
            host=host,
            port=port,
            username=env.get("ALFRED_SMTP_USER") or imap.username,
            password=env.get("ALFRED_SMTP_PASSWORD") or imap.password,
            from_address=from_address,
            from_name=env.get("ALFRED_FROM_NAME", ""),
            signature=env.get("ALFRED_SIGNATURE", ""),
        )


class SmtpSender:
    def __init__(self, config: SmtpConfig, connect: Callable[[SmtpConfig], Any] | None = None) -> None:
        self._cfg = config
        self._connect = connect or self._default_connect

    @staticmethod
    def _default_connect(cfg: SmtpConfig) -> Any:
        context = ssl.create_default_context()
        if cfg.port == 465:
            return smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout_s, context=context)
        conn = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout_s)
        conn.ehlo()
        conn.starttls(context=context)
        conn.ehlo()
        return conn

    def send(self, message: EmailMessage, recipient: str) -> None:
        """Blocking. Raises SmtpError (or SmtpAmbiguous) with a safe message."""
        try:
            conn = self._connect(self._cfg)
        except (OSError, smtplib.SMTPException) as exc:
            raise SmtpError(f"I couldn't connect to the mail server ({type(exc).__name__}).") from None
        try:
            conn.login(self._cfg.username, self._cfg.password)
            refused = conn.send_message(message, from_addr=self._cfg.from_address, to_addrs=[recipient])
            if refused:
                raise SmtpError("The mail server refused the recipient address.")
        except SmtpError:
            raise
        except smtplib.SMTPAuthenticationError:
            raise SmtpError("The mail server rejected the login. Check the app password.") from None
        except smtplib.SMTPRecipientsRefused:
            raise SmtpError("The mail server refused the recipient address.") from None
        except (TimeoutError, smtplib.SMTPServerDisconnected):
            raise SmtpAmbiguous(
                "The connection dropped while sending, so the reply may or may not have gone out. "
                "Check your Sent folder before trying again."
            ) from None
        except (smtplib.SMTPException, OSError) as exc:
            raise SmtpError(f"Sending failed ({type(exc).__name__}).") from None
        finally:
            try:
                conn.quit()
            except Exception:
                pass
