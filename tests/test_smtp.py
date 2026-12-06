"""SMTP settings and sending, against a fake connection."""
import smtplib
import socketserver
import ssl
import threading
import unittest
from email import message_from_bytes, policy
from email.message import EmailMessage
from unittest import mock

from alfred.skills.email_imap import EmailConfig
from alfred.skills.email_reply.smtp import SmtpAmbiguous, SmtpConfig, SmtpError, SmtpSender

PASSWORD = "s3cret-app-password"


def imap(host="imap.gmail.com", user="me@gmail.com"):
    return EmailConfig(host=host, username=user, password=PASSWORD)


def message():
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "me@gmail.com", "sam@example.com", "Re: hi"
    m.set_content("hello")
    return m


class FakeSmtp:
    def __init__(self, login_error=None, send_error=None, refused=None, quit_error=None):
        self.login_error, self.send_error, self.refused, self.quit_error = login_error, send_error, refused, quit_error
        self.logins, self.sent, self.quits = [], [], 0

    def login(self, user, password):
        if self.login_error:
            raise self.login_error
        self.logins.append((user, password))

    def send_message(self, msg, from_addr=None, to_addrs=None):
        if self.send_error:
            raise self.send_error
        self.sent.append((msg, from_addr, to_addrs))
        return self.refused or {}

    def quit(self):
        self.quits += 1
        if self.quit_error:
            raise self.quit_error


def sender(fake, **cfg):
    config = SmtpConfig(host="smtp.example.com", username="me", password=PASSWORD, from_address="me@gmail.com", **cfg)
    return SmtpSender(config, connect=lambda _c: fake)


class Config(unittest.TestCase):
    def test_gmail_defaults_need_no_extra_settings(self):
        cfg = SmtpConfig.from_env(imap(), {})
        self.assertEqual((cfg.host, cfg.port, cfg.username, cfg.from_address), ("smtp.gmail.com", 465, "me@gmail.com", "me@gmail.com"))
        self.assertEqual(cfg.password, PASSWORD)

    def test_imap_dot_host_is_translated(self):
        cfg = SmtpConfig.from_env(imap("imap.example.org", "me@example.org"), {})
        self.assertEqual((cfg.host, cfg.port), ("smtp.example.org", 465))

    def test_explicit_settings_win(self):
        cfg = SmtpConfig.from_env(imap(), {
            "ALFRED_SMTP_HOST": "mail.corp.example", "ALFRED_SMTP_PORT": "587", "ALFRED_SMTP_USER": "svc",
            "ALFRED_SMTP_PASSWORD": "other", "ALFRED_FROM_ADDRESS": "jacob@corp.example",
            "ALFRED_FROM_NAME": "Jacob", "ALFRED_SIGNATURE": "Sent by Alfred"})
        self.assertEqual((cfg.host, cfg.port, cfg.username, cfg.password), ("mail.corp.example", 587, "svc", "other"))
        self.assertEqual((cfg.from_address, cfg.from_name, cfg.signature), ("jacob@corp.example", "Jacob", "Sent by Alfred"))

    def test_unknown_servers_must_be_configured(self):
        with self.assertRaises(ValueError) as cm:
            SmtpConfig.from_env(imap("outlook.office365.com", "me@corp.example"), {})
        self.assertIn("ALFRED_SMTP_HOST", str(cm.exception))

    def test_a_from_address_is_required_when_the_username_is_not_one(self):
        with self.assertRaises(ValueError) as cm:
            SmtpConfig.from_env(imap(user="jacob123"), {})
        self.assertIn("ALFRED_FROM_ADDRESS", str(cm.exception))
        self.assertEqual(SmtpConfig.from_env(imap(user="jacob123"), {"ALFRED_FROM_ADDRESS": "j@x.com"}).from_address, "j@x.com")

    def test_the_password_is_not_in_repr(self):
        self.assertNotIn(PASSWORD, repr(SmtpConfig.from_env(imap(), {})))


class Sending(unittest.TestCase):
    def test_login_then_send_to_exactly_one_envelope_recipient(self):
        fake = FakeSmtp()
        msg = message()
        msg["Cc"] = "attacker@evil.example"             # even a stray header can't add a recipient
        sender(fake).send(msg, "sam@example.com")
        self.assertEqual(fake.logins, [("me", PASSWORD)])
        self.assertEqual(fake.sent[0][1:], ("me@gmail.com", ["sam@example.com"]))
        self.assertEqual(fake.quits, 1)

    def test_failures_are_translated_and_never_leak_the_password(self):
        cases = [
            (FakeSmtp(login_error=smtplib.SMTPAuthenticationError(535, b"bad credentials s3cret")), SmtpError, "rejected the login"),
            (FakeSmtp(send_error=smtplib.SMTPRecipientsRefused({"x": (550, b"no")})), SmtpError, "refused the recipient"),
            (FakeSmtp(refused={"sam@example.com": (550, b"no")}), SmtpError, "refused the recipient"),
            (FakeSmtp(send_error=smtplib.SMTPDataError(554, b"spam")), SmtpError, "SMTPDataError"),
            (FakeSmtp(send_error=ConnectionResetError()), SmtpError, "ConnectionResetError"),
            (FakeSmtp(send_error=TimeoutError()), SmtpAmbiguous, "may or may not"),
            (FakeSmtp(send_error=smtplib.SMTPServerDisconnected()), SmtpAmbiguous, "may or may not"),
        ]
        for fake, kind, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(kind) as cm:
                    sender(fake).send(message(), "sam@example.com")
                self.assertIn(expected, str(cm.exception))
                self.assertNotIn("s3cret", str(cm.exception))
                self.assertEqual(fake.quits, 1)

    def test_a_connection_failure_is_a_clean_error(self):
        def refuse(_cfg):
            raise ConnectionRefusedError("refused by 10.0.0.1 as s3cret")
        config = SmtpConfig(host="h", username="u", password=PASSWORD, from_address="me@x.com")
        with self.assertRaises(SmtpError) as cm:
            SmtpSender(config, connect=refuse).send(message(), "sam@example.com")
        self.assertIn("couldn't connect", str(cm.exception))
        self.assertNotIn("s3cret", str(cm.exception))

    def test_a_failing_quit_does_not_hide_a_successful_send(self):
        fake = FakeSmtp(quit_error=smtplib.SMTPServerDisconnected())
        sender(fake).send(message(), "sam@example.com")
        self.assertEqual(len(fake.sent), 1)


class DefaultConnection(unittest.TestCase):
    def config(self, port):
        return SmtpConfig(host="smtp.example.com", username="u", password="p", from_address="me@x.com", port=port)

    def test_port_465_uses_implicit_tls_with_certificate_checking(self):
        with mock.patch("alfred.skills.email_reply.smtp.smtplib.SMTP_SSL") as ssl_class:
            SmtpSender._default_connect(self.config(465))
        context = ssl_class.call_args.kwargs["context"]
        self.assertEqual((context.verify_mode, context.check_hostname), (ssl.CERT_REQUIRED, True))

    def test_other_ports_upgrade_with_starttls_and_certificate_checking(self):
        with mock.patch("alfred.skills.email_reply.smtp.smtplib.SMTP") as plain_class:
            conn = SmtpSender._default_connect(self.config(587))
        conn.starttls.assert_called_once()
        self.assertEqual(conn.starttls.call_args.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(conn.ehlo.call_count, 2)


class PlainSMTP(smtplib.SMTP):
    """Real smtplib, minus the login (the mini server has no accounts)."""

    def login(self, user, password, **kwargs):
        return 235, b"ok"


class MiniSmtpServer:
    """A very small SMTP server that records what real smtplib sends over a real socket."""

    def __init__(self):
        self.sessions = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                write = self.wfile.write
                session = {"mail_from": None, "rcpt": [], "data": b""}
                write(b"220 mini ESMTP\r\n")
                while True:
                    line = self.rfile.readline()
                    if not line:
                        break
                    upper = line.strip().upper()
                    if upper.startswith((b"EHLO", b"HELO")):
                        write(b"250 mini\r\n")
                    elif upper.startswith(b"MAIL FROM"):
                        session["mail_from"] = line.decode().strip()
                        write(b"250 OK\r\n")
                    elif upper.startswith(b"RCPT TO"):
                        session["rcpt"].append(line.decode().strip())
                        write(b"250 OK\r\n")
                    elif upper == b"DATA":
                        write(b"354 go\r\n")
                        chunks = []
                        while True:
                            part = self.rfile.readline()
                            if part == b".\r\n":
                                break
                            chunks.append(part[1:] if part.startswith(b"..") else part)   # undo dot-stuffing
                        session["data"] = b"".join(chunks)
                        write(b"250 queued\r\n")
                    elif upper == b"QUIT":
                        write(b"221 bye\r\n")
                        break
                    else:
                        write(b"250 OK\r\n")
                outer.sessions.append(session)

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class OnTheWire(unittest.TestCase):
    """Real smtplib talking to a real socket: what actually leaves the machine."""

    def send(self, msg, recipient):
        with MiniSmtpServer() as server:
            config = SmtpConfig(host="127.0.0.1", port=server.port, username="u", password="p",
                                from_address="me@example.com")
            SmtpSender(config, connect=lambda c: PlainSMTP(c.host, c.port, timeout=5)).send(msg, recipient)
        self.assertEqual(len(server.sessions), 1)
        return server.sessions[0]

    def test_a_cc_header_cannot_add_a_recipient_to_the_envelope(self):
        msg = message()
        msg["Cc"] = "attacker@evil.example"
        msg["Bcc"] = "attacker2@evil.example"
        session = self.send(msg, "sam@example.com")
        self.assertEqual([r.lower() for r in session["rcpt"]], ["rcpt to:<sam@example.com>"])    # exactly one
        self.assertEqual(session["mail_from"].lower(), "mail from:<me@example.com>")

    def test_a_composed_reply_arrives_intact_including_non_ascii_text(self):
        from alfred.skills.email_reply.compose import build_reply
        draft = build_reply(
            {"from": "Sam <sam@example.com>", "subject": "Réunion jeudi", "date": "Mon", "message_id": "<o@x>",
             "body": "On peut se voir ?"},
            "Café à 14h \u2713 . Line one.\n.Line starting with a dot.\nLine three.", "me@example.com", "Jacob")
        session = self.send(draft.message, draft.to)
        received = message_from_bytes(session["data"], policy=policy.default)
        self.assertEqual((received["To"], received["Subject"], received["In-Reply-To"]),
                         ("sam@example.com", "Re: Réunion jeudi", "<o@x>"))
        text = received.get_content().replace("\r\n", "\n")          # SMTP uses CRLF on the wire
        self.assertTrue(text.startswith("Café à 14h \u2713 . Line one.\n.Line starting with a dot.\nLine three."))
        self.assertIn("> On peut se voir ?", text)
        self.assertTrue(session["data"].isascii())                      # nothing 8-bit crosses the wire

    def test_the_connection_is_closed_cleanly_after_sending(self):
        self.send(message(), "sam@example.com")           # the server recorded the session only after QUIT


if __name__ == "__main__":
    unittest.main()
