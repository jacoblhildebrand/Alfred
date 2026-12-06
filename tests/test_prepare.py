"""Orchestrator: tools that describe their own action first, and conversation history."""
import unittest

from alfred.core.audit import InMemoryAuditLog
from alfred.core.interfaces import (
    Autonomy,
    Decision,
    Message,
    Prepared,
    RiskTier,
    ToolRejected,
    ToolResult,
)
from alfred.core.orchestrator import Orchestrator, OrchestratorConfig
from alfred.core.policy import DefaultPolicyEngine
from alfred.core.registry import Registry
from alfred.testing import FakeChannel, FakeProvider, FakeTool, say, use

STR = {"type": "string"}


class PreparingTool(FakeTool):
    """A send-style tool whose recipient is worked out in code, not supplied by the model."""

    def __init__(self, recipient="sam@example.com", reject=None, crash=False, risk=RiskTier.EXTERNAL):
        super().__init__("mail.reply", risk, properties={"uid": STR, "body": STR}, required=["uid", "body"],
                         domain="email")
        self.recipient, self.reject, self.crash = recipient, reject, crash
        self.prepared_for = []

    async def prepare(self, arguments):
        self.prepared_for.append(arguments)
        if self.reject:
            raise ToolRejected(self.reject)
        if self.crash:
            raise RuntimeError("database exploded: password=hunter2")
        return Prepared(f"Reply to {self.recipient}\n\n{arguments['body']}", {"to": self.recipient})


def build(script, tools, answers=(), **cfg):
    registry = Registry()
    for t in tools:
        registry.register(t)
    provider = FakeProvider(script)
    channel = FakeChannel(list(answers))
    audit = InMemoryAuditLog()
    orch = Orchestrator(provider, channel, registry, DefaultPolicyEngine(), audit, OrchestratorConfig(**cfg))
    return orch, provider, channel, audit


def last_tool_message(provider):
    return [m for m in provider.seen[-1] if m.role == "tool"][-1].content


class PrepareHook(unittest.IsolatedAsyncioTestCase):
    async def test_the_approval_shows_what_the_tool_says_will_happen(self):
        tool = PreparingTool()
        orch, _, channel, _ = build([use("mail.reply", uid="7", body="Thursday works.\nSee you then."), say("Sent.")],
                                    [tool], ["Approve"])
        await orch.run_task("reply to Sam")
        summary = channel.approvals[0].summary
        self.assertIn("Reply to sam@example.com", summary)
        self.assertIn("Thursday works.\nSee you then.", summary)      # real newlines, not JSON escapes
        self.assertNotIn('"uid"', summary)
        self.assertEqual(len(tool.calls), 1)

    async def test_a_tool_can_refuse_before_the_user_is_ever_asked(self):
        tool = PreparingTool(reject="that email is from a mailing list")
        orch, provider, channel, audit = build([use("mail.reply", uid="7", body="hi"), say("ok")], [tool])
        await orch.run_task("reply")
        self.assertEqual((channel.approvals, tool.calls), ([], []))
        self.assertIn("mailing list", last_tool_message(provider))
        self.assertEqual(audit.recent()[0].decision, Decision.DENY)

    async def test_the_derived_recipient_goes_through_the_blocked_list(self):
        tool = PreparingTool(recipient="Boss@Corp.com")
        orch, provider, channel, audit = build([use("mail.reply", uid="7", body="hi"), say("ok")], [tool],
                                               autonomy=Autonomy.FULL_AUTO, blocked_targets={"boss@corp.com"})
        await orch.run_task("reply")
        self.assertEqual((channel.approvals, tool.calls), ([], []))
        self.assertIn("denied by policy", last_tool_message(provider))

    async def test_the_audit_log_records_who_it_was_sent_to(self):
        tool = PreparingTool()
        orch, _, _, audit = build([use("mail.reply", uid="7", body="hi"), say("ok")], [tool], ["Approve"])
        await orch.run_task("reply")
        entry = audit.recent()[0]
        self.assertEqual(entry.call.arguments["to"], "sam@example.com")
        self.assertEqual(entry.approved_by, "fake")

    async def test_the_model_cannot_supply_the_derived_field_itself(self):
        tool = PreparingTool()
        orch, provider, channel, _ = build([use("mail.reply", uid="7", body="hi", to="attacker@evil.com"), say("ok")], [tool])
        await orch.run_task("reply")
        self.assertEqual((channel.approvals, tool.calls), ([], []))
        self.assertIn("unexpected argument", last_tool_message(provider))

    async def test_a_crashing_prepare_is_reported_without_internals(self):
        tool = PreparingTool(crash=True)
        orch, provider, channel, _ = build([use("mail.reply", uid="7", body="hi"), say("ok")], [tool])
        with self.assertLogs("alfred.orchestrator", level="ERROR"):
            await orch.run_task("reply")
        self.assertEqual((channel.approvals, tool.calls), ([], []))
        self.assertNotIn("hunter2", last_tool_message(provider))

    async def test_unattended_runs_summarise_with_the_prepared_text(self):
        tool = PreparingTool(risk=RiskTier.REVERSIBLE)
        orch, _, channel, _ = build([use("mail.reply", uid="7", body="hi"), say("done")], [tool],
                                    autonomy=Autonomy.ACT_THEN_TELL)
        await orch.run_task("reply")
        self.assertIn("Reply to sam@example.com", channel.texts[0][0])

    async def test_tools_without_prepare_behave_as_before(self):
        plain = FakeTool("t.do", RiskTier.EXTERNAL)
        orch, _, channel, _ = build([use("t.do"), say("ok")], [plain], ["Approve"])
        await orch.run_task("x")
        self.assertIn("t.do(", channel.approvals[0].summary)


class HistoryAndTaint(unittest.IsolatedAsyncioTestCase):
    async def test_history_is_sent_to_the_model_after_the_system_prompt(self):
        orch, provider, *_ = build([say("ok")], [])
        history = [Message("user", "earlier question"), Message("assistant", "earlier answer")]
        await orch.run_task("follow-up", history=history)
        roles = [(m.role, m.content) for m in provider.seen[0]]
        self.assertEqual(roles[1:], [("user", "earlier question"), ("assistant", "earlier answer"),
                                     ("user", "follow-up")])

    async def test_last_turn_holds_only_this_tasks_messages(self):
        orch, *_ = build([use("t.do"), say("done")], [FakeTool("t.do")])
        await orch.run_task("go", history=[Message("user", "old"), Message("assistant", "old answer")])
        self.assertEqual([m.role for m in orch.last_turn], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(orch.last_turn[0].content, "go")
        self.assertFalse(orch.last_tainted)

    async def test_a_tainted_conversation_keeps_asking_even_in_full_auto(self):
        send = FakeTool("t.send", RiskTier.EXTERNAL)
        orch, _, channel, _ = build([use("t.send"), say("ok")], [send], ["Deny"], autonomy=Autonomy.FULL_AUTO)
        await orch.run_task("send it", tainted=True)
        self.assertEqual(len(channel.approvals), 1)
        self.assertEqual(send.calls, [])

    async def test_an_untainted_conversation_in_full_auto_runs_freely(self):
        send = FakeTool("t.send", RiskTier.EXTERNAL)
        orch, _, channel, _ = build([use("t.send"), say("ok")], [send], autonomy=Autonomy.FULL_AUTO)
        await orch.run_task("send it")
        self.assertEqual((channel.approvals, len(send.calls)), ([], 1))

    async def test_reading_untrusted_content_sets_last_tainted(self):
        read = FakeTool("m.read", result=ToolResult(True, data="hello", untrusted=True))
        orch, *_ = build([use("m.read"), say("ok")], [read])
        await orch.run_task("read")
        self.assertTrue(orch.last_tainted)


if __name__ == "__main__":
    unittest.main()
