"""Whole-system check: real TelegramChannel (fake Bot API) + monitor + chat loop + orchestrator."""
import asyncio
import json
import unittest

from alfred.app import serve_chat
from alfred.channels.telegram import TelegramChannel, TelegramConfig
from alfred.core.audit import InMemoryAuditLog
from alfred.core.interfaces import ApprovalRequest, RiskTier, ToolCall
from alfred.core.orchestrator import Orchestrator, OrchestratorConfig
from alfred.core.policy import DefaultPolicyEngine
from alfred.core.registry import Registry
from alfred.core.state import StateStore
from alfred.skills.email_imap.monitor import EmailMonitor
from alfred.skills.email_imap.triage import Triager
from alfred.testing import FakeProvider, FakeSTT, FakeTool, FakeTTS, say, use
from alfred.skills import email_imap
from alfred.skills.email_imap import ImapClient
from alfred.skills.email_reply.tool import ReplyTool
from tests.test_reply_tool import IMAP_CFG, SMTP_CFG, FakeSender, inbox
from tests.test_monitor import FakeMailClient
from tests.test_telegram import OWNER, TOKEN, FakeTelegram, until


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = FakeTelegram()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)

    async def test_notifications_chat_and_approvals_share_one_channel(self):
        channel = TelegramChannel(TelegramConfig(token=TOKEN, chat_id=OWNER, api_base=self.server.url,
                                                 poll_timeout_s=0, retry_base_s=0.01, drop_backlog_on_start=False))
        self.addAsyncCleanup(channel.close)

        # --- monitor: a new urgent email becomes a real (non-silent) Telegram message
        mail = FakeMailClient()
        mail.add(1)
        verdict = json.dumps({"category": "urgent", "summary": "Sam needs the report today.",
                              "reason": "deadline", "suspicious": False})
        monitor = EmailMonitor(mail, Triager(FakeProvider([say(verdict)])), channel, StateStore())
        await monitor.poll_once()                                  # baseline
        mail.add(2, subject="Report due")
        await monitor.poll_once()
        urgent = [p for p in self.server.calls_to("sendMessage") if "[URGENT]" in p.get("text", "")]
        self.assertEqual(len(urgent), 1)
        self.assertFalse(urgent[0]["disable_notification"])
        self.assertIn("Report due", urgent[0]["text"])

        # --- chat: a message from you runs a task, the answer comes back
        cal = FakeTool("calendar.read")
        send = FakeTool("email.send", RiskTier.EXTERNAL, properties={"to": {"type": "string"}}, required=["to"])
        registry = Registry()
        registry.register(cal)
        registry.register(send)
        provider = FakeProvider([use("calendar.read"), say("You're free all day."),
                                 use("email.send", to="sam@example.com"), say("Sent it.")])
        orch = Orchestrator(provider, channel, registry, DefaultPolicyEngine(), InMemoryAuditLog(),
                            OrchestratorConfig())
        chat = asyncio.create_task(serve_chat(channel, orch))
        self.addAsyncCleanup(lambda: asyncio.gather(chat, return_exceptions=True))

        self.server.push_message("am I free today?")
        self.assertTrue(await until(lambda: any(
            p.get("text") == "You're free all day." for p in self.server.calls_to("sendMessage"))))

        # --- approval: a send request shows buttons; tapping Approve lets it run
        self.server.push_message("email Sam")
        self.assertTrue(await until(lambda: any(
            "reply_markup" in p for p in self.server.calls_to("sendMessage"))))
        approval = [p for p in self.server.calls_to("sendMessage") if "reply_markup" in p][0]
        self.assertIn("email.send", approval["text"])
        callback = approval["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(send.calls, [])                           # nothing sent before you tap
        self.server.push_callback(callback)
        self.assertTrue(await until(lambda: any(
            p.get("text") == "Sent it." for p in self.server.calls_to("sendMessage"))))
        self.assertEqual(len(send.calls), 1)


    async def test_voice_note_in_voice_reply_out_over_telegram(self):
        channel = TelegramChannel(TelegramConfig(token=TOKEN, chat_id=OWNER, api_base=self.server.url,
                                                 poll_timeout_s=0, retry_base_s=0.01, drop_backlog_on_start=False))
        self.addAsyncCleanup(channel.close)
        orch = Orchestrator(FakeProvider([say("Nothing urgent today.")]), channel, Registry(),
                            DefaultPolicyEngine(), InMemoryAuditLog(), OrchestratorConfig())
        stt, tts = FakeSTT("anything urgent?"), FakeTTS()
        chat = asyncio.create_task(serve_chat(channel, orch, stt, tts))
        self.addAsyncCleanup(lambda: asyncio.gather(chat, return_exceptions=True))

        self.server.files["voice/v1.oga"] = b"OGG-FROM-PHONE"
        self.server.push_message(voice={"file_id": "v1", "mime_type": "audio/ogg", "file_size": 14})
        self.assertTrue(await until(lambda: self.server.calls_to("sendVoice")))
        self.assertEqual(stt.calls, [(b"OGG-FROM-PHONE", "audio/ogg")])      # the phone's audio reached the STT
        self.assertIn(b"AUDIO", self.server.calls_to("sendVoice")[0])         # the spoken reply was uploaded
        self.assertIn(b'filename="voice.ogg"', self.server.calls_to("sendVoice")[0])
        self.assertTrue(await until(lambda: any(
            p.get("text") == "Nothing urgent today." and p["disable_notification"]
            for p in self.server.calls_to("sendMessage"))))                   # silent text copy


    async def test_replying_to_an_email_over_telegram_needs_your_tap_and_sends_what_you_saw(self):
        channel = TelegramChannel(TelegramConfig(token=TOKEN, chat_id=OWNER, api_base=self.server.url,
                                                 poll_timeout_s=0, retry_base_s=0.01, drop_backlog_on_start=False))
        self.addAsyncCleanup(channel.close)
        mailbox = inbox()
        registry = Registry()
        email_imap.register(registry, IMAP_CFG, connect=lambda _c: mailbox)
        sender = FakeSender()
        registry.register(ReplyTool(ImapClient(IMAP_CFG, connect=lambda _c: mailbox), sender, SMTP_CFG, StateStore()))
        provider = FakeProvider([use("email.read", uid="1"),
                                 use("email.reply", uid="1", body="Thursday works."),
                                 say("Sent your reply to Sam.")])
        orch = Orchestrator(provider, channel, registry, DefaultPolicyEngine(), InMemoryAuditLog(), OrchestratorConfig())
        chat = asyncio.create_task(serve_chat(channel, orch))
        self.addAsyncCleanup(lambda: asyncio.gather(chat, return_exceptions=True))

        self.server.push_message("reply to Sam: yes, Thursday works")
        self.assertTrue(await until(lambda: any("reply_markup" in p for p in self.server.calls_to("sendMessage"))))
        approval = [p for p in self.server.calls_to("sendMessage") if "reply_markup" in p][0]
        for expected in ("To: sam@example.com", "Subject: Re: Thursday?", "Thursday works."):
            self.assertIn(expected, approval["text"])
        self.assertEqual(sender.sent, [])                                       # nothing goes out before the tap

        self.server.push_callback(approval["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        self.assertTrue(await until(lambda: any(
            p.get("text") == "Sent your reply to Sam." for p in self.server.calls_to("sendMessage"))))
        self.assertEqual([r for _, r in sender.sent], ["sam@example.com"])
        self.assertTrue(await until(lambda: any(
            "Decision: Approve" in p["text"] for p in self.server.calls_to("editMessageText"))))


if __name__ == "__main__":
    unittest.main()
