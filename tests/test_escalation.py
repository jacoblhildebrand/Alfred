"""Escalation: message first, alarms only if unacknowledged, repeating, cleared on acknowledgement."""
import asyncio
import inspect
import json
import unittest
from datetime import datetime, time

from alfred.alerts import PagerError
from alfred.alerts.escalator import EscalatingChannel, EscalationPolicy, Escalator
from alfred.core.interfaces import ApprovalRequest, ToolCall, Urgency
from alfred.core.state import StateStore
from alfred.skills.email_imap.monitor import EmailMonitor, MonitorConfig
from alfred.skills.email_imap.triage import Triager
from alfred.testing import FakeChannel, FakeProvider, say
from tests.test_monitor import FakeMailClient
from tests.test_telegram import until


class FakePager:
    def __init__(self, fail=None, fail_first=0):
        self.sent, self.withdrawn = [], []
        self.attempts = 0
        self.fail, self.fail_first = fail, fail_first

    async def page(self, message):
        self.attempts += 1
        if self.fail or self.attempts <= self.fail_first:
            raise self.fail or PagerError("the ntfy server is down")
        self.sent.append(message)
        return f"h{len(self.sent)}"

    async def withdraw(self, handle):
        self.withdrawn.append(handle)


class FakeAck:
    def __init__(self):
        self._event = asyncio.Event()

    def ack(self):
        self._event.set()

    async def wait(self, timeout):
        try:
            await asyncio.wait_for(self._event.wait(), max(timeout, 0.0))
            return True
        except asyncio.TimeoutError:
            return False


class AckChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.acks = []

    async def send_acknowledgeable(self, text, urgency=Urgency.URGENT):
        self.texts.append((text, urgency))
        ack = FakeAck()
        self.acks.append(ack)
        return ack


def policy(**kw):
    base = dict(page_after_s=0.05, repeat_every_s=0.05, max_pages=3, max_per_hour=100, max_per_day=100, min_gap_s=0.0)
    base.update(kw)
    return EscalationPolicy(**base)


class Clock:
    def __init__(self):
        self.t = 1_000_000.0
        self.now = datetime(2026, 11, 30, 14, 0)

    def __call__(self):
        return self.t


def build(pol=None, pager=None, store=None, clock=None, channel=None):
    clock = clock or Clock()
    channel = channel or AckChannel()
    pager = pager or FakePager()
    store = store if store is not None else StateStore()
    esc = Escalator(channel, pager, pol or policy(), store, clock=clock, now=lambda: clock.now)
    return esc, channel, pager, store, clock


def notes(channel):
    return [t for t, u in channel.texts if u is Urgency.LOW]


class EscalationCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(self._close)

    async def _close(self):
        if hasattr(self, "esc"):
            await self.esc.close()


class TheLadder(EscalationCase):
    async def test_an_acknowledged_alert_never_sets_off_an_alarm(self):
        self.esc, channel, pager, _, _ = build()
        await self.esc.alert("[URGENT] Sam: report due")
        self.assertEqual(channel.texts[0], ("[URGENT] Sam: report due", Urgency.URGENT))
        channel.acks[0].ack()
        await asyncio.sleep(0.25)
        self.assertEqual(pager.sent, [])

    async def test_an_unacknowledged_alert_sets_off_the_fixed_message_and_tells_you(self):
        self.esc, channel, pager, store, _ = build(pol=policy(max_pages=1))
        await self.esc.alert("[URGENT] secret email details")
        self.assertTrue(await until(lambda: pager.sent))
        self.assertEqual(pager.sent, ["Alfred: you have an urgent message. Open Telegram."])
        self.assertNotIn("secret", " ".join(pager.sent))                       # email content never reaches the alarm
        self.assertTrue(await until(lambda: notes(channel)))
        self.assertIn("I set off an alarm on your phone at 14:00", notes(channel)[0])
        self.assertEqual(store.pages_since(0), 1)

    async def test_the_alarm_repeats_up_to_the_limit_and_then_stops(self):
        self.esc, _, pager, _, _ = build(pol=policy(max_pages=4))
        await self.esc.alert("urgent")
        await asyncio.sleep(0.6)
        self.assertEqual(len(pager.sent), 4)
        self.assertEqual(pager.withdrawn, [])                                  # nobody acknowledged, so nothing is cleared

    async def test_acknowledging_stops_the_repeats_and_clears_every_alarm(self):
        self.esc, channel, pager, _, _ = build(pol=policy(max_pages=10, repeat_every_s=0.05))
        await self.esc.alert("urgent")
        self.assertTrue(await until(lambda: len(pager.sent) >= 2))
        channel.acks[0].ack()
        self.assertTrue(await until(lambda: pager.withdrawn))
        sent_when_acked = len(pager.sent)
        self.assertEqual(sorted(pager.withdrawn), sorted(f"h{i}" for i in range(1, sent_when_acked + 1)))
        await asyncio.sleep(0.3)
        self.assertEqual(len(pager.sent), sent_when_acked)                     # and nothing more goes out

    async def test_a_failing_pager_is_reported_once_and_does_not_crash_anything(self):
        pager = FakePager(fail=PagerError("The ntfy server's rate limit was hit."))
        self.esc, channel, _, store, _ = build(pager=pager, pol=policy(max_pages=3))
        await self.esc.alert("urgent")
        await asyncio.sleep(0.4)
        self.assertEqual(pager.attempts, 3)                                    # bounded by max_pages
        failures = [n for n in notes(channel) if "couldn't" in n]
        self.assertEqual(len(failures), 1)
        self.assertIn("rate limit", failures[0])
        self.assertEqual(store.pages_since(0), 0)                              # nothing was sent, so nothing counted

    async def test_a_pager_that_recovers_still_gets_the_alarm_through(self):
        pager = FakePager(fail_first=1)
        self.esc, channel, _, _, _ = build(pager=pager, pol=policy(max_pages=3))
        await self.esc.alert("urgent")
        self.assertTrue(await until(lambda: pager.sent))
        self.assertTrue(any("couldn't" in n for n in notes(channel)))
        self.assertTrue(any("I set off an alarm" in n for n in notes(channel)))

    async def test_an_unexpected_pager_error_is_contained_and_not_echoed(self):
        self.esc, channel, _, _, _ = build(pager=FakePager(fail=RuntimeError("token=hunter2")), pol=policy(max_pages=1))
        await self.esc.alert("urgent")
        self.assertTrue(await until(lambda: notes(channel)))
        self.assertNotIn("hunter2", " ".join(notes(channel)))

    async def test_a_channel_that_cannot_acknowledge_never_sets_off_alarms(self):
        plain = FakeChannel()
        self.esc, _, pager, _, _ = build(channel=plain)
        with self.assertLogs("alfred.alerts", level="WARNING"):
            await self.esc.alert("urgent")
        self.assertEqual(plain.texts, [("urgent", Urgency.URGENT)])
        await asyncio.sleep(0.3)
        self.assertEqual(pager.sent, [])

    async def test_closing_before_the_first_alarm_means_no_alarm(self):
        self.esc, _, pager, _, _ = build(pol=policy(page_after_s=0.2))
        await self.esc.alert("urgent")
        await self.esc.close()
        await asyncio.sleep(0.4)
        self.assertEqual(pager.sent, [])

    async def test_closing_while_alarms_are_active_clears_them(self):
        self.esc, _, pager, _, _ = build(pol=policy(max_pages=10, repeat_every_s=0.05))
        await self.esc.alert("urgent")
        self.assertTrue(await until(lambda: pager.sent))
        sent = len(pager.sent)
        await self.esc.close()
        self.assertGreaterEqual(len(pager.withdrawn), 1)
        self.assertLessEqual(len(pager.withdrawn), sent + 1)


class HardLimits(EscalationCase):
    async def run_alert(self, wait=0.4, **kw):
        self.esc, channel, pager, store, clock = build(**kw)
        await self.esc.alert("urgent")
        await asyncio.sleep(wait)
        await self.esc.close()
        return pager, store, clock

    async def test_quiet_hours_block_alarms_but_not_the_message(self):
        clock = Clock()
        clock.now = datetime(2026, 11, 30, 23, 30)
        pager, *_ = await self.run_alert(clock=clock, pol=policy(quiet_hours=(time(22, 0), time(7, 0))))
        self.assertEqual(pager.sent, [])

    async def test_outside_quiet_hours_alarms_are_sent(self):
        clock = Clock()
        clock.now = datetime(2026, 11, 30, 12, 0)
        pager, *_ = await self.run_alert(clock=clock, pol=policy(quiet_hours=(time(22, 0), time(7, 0)), max_pages=1))
        self.assertEqual(len(pager.sent), 1)

    async def test_the_hourly_limit_holds_mid_ladder(self):
        store, clock = StateStore(), Clock()
        store.record_page(clock.t - 600)
        pager, *_ = await self.run_alert(store=store, clock=clock, pol=policy(max_per_hour=3, max_pages=10))
        self.assertEqual(len(pager.sent), 2)                                   # one slot was already used this hour

    async def test_the_daily_limit_holds_even_when_the_hourly_one_is_clear(self):
        store, clock = StateStore(), Clock()
        for hours_ago in (2, 3, 5, 8):
            store.record_page(clock.t - hours_ago * 3600)
        pager, *_ = await self.run_alert(store=store, clock=clock, pol=policy(max_per_hour=5, max_per_day=4))
        self.assertEqual(pager.sent, [])

    async def test_the_minimum_gap_prevents_a_burst(self):
        store, clock = StateStore(), Clock()
        store.record_page(clock.t - 5)
        pager, *_ = await self.run_alert(store=store, clock=clock, pol=policy(min_gap_s=60))
        self.assertEqual(pager.sent, [])

    async def test_two_alerts_at_once_do_not_double_the_alarms(self):
        self.esc, channel, pager, _, _ = build(pol=policy(min_gap_s=600, max_pages=3))
        await self.esc.alert("first urgent")
        await self.esc.alert("second urgent")
        await asyncio.sleep(0.4)
        self.assertEqual(len(pager.sent), 1)

    async def test_limits_survive_a_restart(self):
        store, clock = StateStore(), Clock()
        pager, *_ = await self.run_alert(store=store, clock=clock, pol=policy(max_per_hour=1, max_pages=3))
        self.assertEqual(len(pager.sent), 1)
        pager2, *_ = await self.run_alert(store=store, clock=clock, pol=policy(max_per_hour=1, max_pages=3))
        self.assertEqual(pager2.sent, [])                                      # a brand new Escalator, same store

    async def test_there_is_no_way_to_choose_where_an_alarm_goes(self):
        self.assertEqual(list(inspect.signature(Escalator.alert).parameters), ["self", "text"])
        self.assertNotIn("topic", inspect.signature(FakePager.page).parameters)


class Approvals(EscalationCase):
    def request(self):
        return ApprovalRequest("r1", "email.reply(...)", ToolCall("email.reply", {}))

    async def make(self, **kw):
        self.esc, channel, pager, _, _ = build(pol=policy(for_approvals=True, approval_page_after_s=0.05, **kw))
        return EscalatingChannel(channel, self.esc), channel, pager

    async def test_an_unanswered_approval_sets_off_alarms_with_its_own_message(self):
        wrapped, channel, pager = await self.make()
        channel.request_approval = lambda req: asyncio.sleep(10)
        task = asyncio.create_task(wrapped.request_approval(self.request()))
        self.assertTrue(await until(lambda: pager.sent))
        self.assertIn("approval", pager.sent[0])
        task.cancel()

    async def test_a_quick_answer_means_no_alarm(self):
        wrapped, channel, pager = await self.make()
        channel._answers = ["Approve"]
        self.assertEqual(await wrapped.request_approval(self.request()), "Approve")
        await asyncio.sleep(0.3)
        self.assertEqual(pager.sent, [])

    async def test_an_approval_that_times_out_stops_alarming_and_clears_what_was_sent(self):
        wrapped, channel, pager = await self.make(max_pages=10)
        channel.request_approval = lambda req: asyncio.sleep(10)
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(wrapped.request_approval(self.request()), 0.2)   # as the orchestrator's timeout does
        sent = len(pager.sent)
        self.assertTrue(await until(lambda: len(pager.withdrawn) == sent))
        await asyncio.sleep(0.2)
        self.assertEqual(len(pager.sent), sent)

    async def test_answering_while_alarms_are_active_clears_them(self):
        wrapped, channel, pager = await self.make(max_pages=10)
        release = asyncio.Event()

        async def slow_answer(req):
            await release.wait()
            return "Approve"
        channel.request_approval = slow_answer
        task = asyncio.create_task(wrapped.request_approval(self.request()))
        self.assertTrue(await until(lambda: pager.sent))
        release.set()
        self.assertEqual(await task, "Approve")
        self.assertTrue(await until(lambda: pager.withdrawn))

    async def test_approval_alarms_are_off_by_default(self):
        self.esc, channel, pager, _, _ = build(pol=policy(approval_page_after_s=0.05))
        wrapped = EscalatingChannel(channel, self.esc)
        channel._answers = ["Approve"]
        await wrapped.request_approval(self.request())
        self.assertIsNone(self.esc.watch_approval())
        await asyncio.sleep(0.2)
        self.assertEqual(pager.sent, [])


class TheWrapper(EscalationCase):
    async def test_only_urgent_messages_are_escalated_everything_else_passes_through(self):
        self.esc, channel, pager, _, _ = build()
        wrapped = EscalatingChannel(channel, self.esc)
        await wrapped.send_text("hello", Urgency.NORMAL)
        await wrapped.send_text("digest", Urgency.LOW)
        await wrapped.send_voice(b"A", "audio/ogg")
        self.assertEqual(channel.texts, [("hello", Urgency.NORMAL), ("digest", Urgency.LOW)])
        self.assertEqual(channel.voices, [(b"A", "audio/ogg")])
        self.assertEqual(channel.acks, [])
        await wrapped.send_text("fire", Urgency.URGENT)
        self.assertEqual(len(channel.acks), 1)

    async def test_the_name_and_other_attributes_come_from_the_inner_channel(self):
        self.esc, channel, *_ = build()
        wrapped = EscalatingChannel(channel, self.esc)
        self.assertEqual(wrapped.name, "fake")
        self.assertIs(wrapped.texts, channel.texts)


def verdict(category, suspicious=False):
    return say(json.dumps({"category": category, "summary": "Sam needs the report today.",
                           "reason": "deadline", "suspicious": suspicious}))


class WithTheEmailMonitor(EscalationCase):
    async def make(self, script):
        mail = FakeMailClient()
        mail.add(1)
        self.esc, channel, pager, _, _ = build(pol=policy(max_pages=1))
        monitor = EmailMonitor(mail, Triager(FakeProvider(script)), EscalatingChannel(channel, self.esc),
                               StateStore(), MonitorConfig())
        await monitor.poll_once()                       # baseline
        mail.add(2, subject="Report due")
        return monitor, channel, pager

    async def test_an_urgent_email_that_you_ignore_ends_in_an_alarm(self):
        monitor, channel, pager = await self.make([verdict("urgent")])
        await monitor.poll_once()
        self.assertTrue(any("[URGENT]" in t and u is Urgency.URGENT for t, u in channel.texts))
        self.assertTrue(await until(lambda: pager.sent))
        self.assertNotIn("Report due", pager.sent[0])

    async def test_an_urgent_email_you_acknowledge_costs_nothing(self):
        monitor, channel, pager = await self.make([verdict("urgent")])
        await monitor.poll_once()
        channel.acks[0].ack()
        await asyncio.sleep(0.3)
        self.assertEqual(pager.sent, [])

    async def test_a_suspicious_email_can_never_set_off_an_alarm(self):
        monitor, channel, pager = await self.make([verdict("urgent", suspicious=True)])
        await monitor.poll_once()
        self.assertEqual(channel.acks, [])                                    # downgraded: no escalation at all
        await asyncio.sleep(0.3)
        self.assertEqual(pager.sent, [])

    async def test_ordinary_mail_never_alarms(self):
        monitor, channel, pager = await self.make([verdict("needs_reply")])
        await monitor.poll_once()
        await asyncio.sleep(0.3)
        self.assertEqual((channel.acks, pager.sent), ([], []))


if __name__ == "__main__":
    unittest.main()
