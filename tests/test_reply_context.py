"""IMAP reply_context and the send-tracking parts of the state store."""
import os
import tempfile
import unittest

from alfred.core.state import MAX_REPLIED, StateStore
from alfred.skills.email_imap import EmailConfig, ImapClient, MailError
from tests.test_email_imap import FakeImap, make_msg

CFG = EmailConfig(host="imap.example.com", username="me@example.com", password="pw")


def client(raw):
    return ImapClient(CFG, connect=lambda _c: FakeImap({1: raw}))


class ReplyContext(unittest.TestCase):
    def test_returns_the_headers_that_decide_who_gets_the_reply(self):
        raw = make_msg("Thursday?", body="Can we meet?", headers={
            "Message-ID": "<abc@example.com>", "References": "<r1@x> <r2@x>",
            "Reply-To": "Sam Work <sam@work.example.com>"})
        ctx = client(raw).reply_context("1")
        self.assertEqual(ctx["from"], "Sam <sam@example.com>")
        self.assertEqual(ctx["reply_to"], "Sam Work <sam@work.example.com>")
        self.assertEqual((ctx["message_id"], ctx["references"]), ("<abc@example.com>", "<r1@x> <r2@x>"))
        self.assertEqual(ctx["subject"], "Thursday?")
        self.assertIn("Can we meet?", ctx["body"])

    def test_automation_markers_are_reported(self):
        raw = make_msg("Newsletter", headers={"Auto-Submitted": "auto-generated", "Precedence": "bulk",
                                              "List-Id": "<news.example.com>"})
        ctx = client(raw).reply_context("1")
        self.assertEqual((ctx["auto_submitted"], ctx["precedence"], ctx["list_id"]),
                         ("auto-generated", "bulk", "<news.example.com>"))

    def test_missing_headers_are_empty_strings(self):
        ctx = client(make_msg("Plain")).reply_context("1")
        self.assertEqual((ctx["reply_to"], ctx["message_id"], ctx["list_id"]), ("", "", ""))

    def test_it_is_read_only_like_everything_else(self):
        fake = FakeImap({1: make_msg("x")})
        ImapClient(CFG, connect=lambda _c: fake).reply_context("1")
        self.assertTrue(all(c[2] is True for c in fake.calls if c[0] == "select"))
        self.assertTrue(all("PEEK" in c[3] for c in fake.calls if c[:2] == ("uid", "FETCH")))

    def test_bad_and_unknown_uids(self):
        with self.assertRaises(MailError):
            client(make_msg("x")).reply_context("1,2")
        with self.assertRaises(MailError):
            client(make_msg("x")).reply_context("99")


class SendTracking(unittest.TestCase):
    def test_sends_are_counted_by_window(self):
        s = StateStore()
        for t in (100, 200, 3000, 3500):
            s.record_send(t)
        self.assertEqual((s.sends_since(3400), s.sends_since(150), s.sends_since(0)), (1, 3, 4))

    def test_old_send_records_are_pruned(self):
        s = StateStore()
        s.record_send(0)
        s.record_send(10 * 24 * 3600)
        self.assertEqual(s.sends_since(0), 1)

    def test_replied_lookup_and_cap(self):
        s = StateStore()
        self.assertIsNone(s.replied_at("<a@x>"))
        s.record_reply("<a@x>", 5.0)
        self.assertEqual(s.replied_at("<a@x>"), 5.0)
        for i in range(MAX_REPLIED + 10):
            s.record_reply(f"<m{i}@x>", float(i))
        self.assertIsNone(s.replied_at("<a@x>"))
        self.assertIsNotNone(s.replied_at(f"<m{MAX_REPLIED + 9}@x>"))

    def test_it_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            s = StateStore(path)
            s.record_send(123.0)
            s.record_reply("<a@x>", 123.0)
            s.save()
            again = StateStore(path)
            self.assertEqual(again.sends_since(0), 1)
            self.assertEqual(again.replied_at("<a@x>"), 123.0)

    def test_an_old_state_file_without_these_fields_still_loads(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            with open(path, "w") as f:
                f.write('{"mailboxes": {}, "pending": [], "junk_ignored": 0, "last_digest_date": null}')
            s = StateStore(path)
            self.assertEqual(s.sends_since(0), 0)
            s.record_send(1.0)


class PageTracking(unittest.TestCase):
    def test_alarms_are_counted_by_window_and_the_latest_is_known(self):
        s = StateStore()
        self.assertIsNone(s.last_page())
        for t in (100, 200, 3000):
            s.record_page(t)
        self.assertEqual((s.pages_since(150), s.pages_since(2500), s.pages_since(0), s.last_page()), (2, 1, 3, 3000))

    def test_old_alarm_records_are_pruned(self):
        s = StateStore()
        s.record_page(0)
        s.record_page(10 * 24 * 3600)
        self.assertEqual(s.pages_since(0), 1)

    def test_alarm_records_survive_a_restart_and_old_files_still_load(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            s = StateStore(path)
            s.record_page(42.0)
            s.save()
            self.assertEqual(StateStore(path).last_page(), 42.0)
            with open(path, "w") as f:
                f.write('{"mailboxes": {}, "pending": [], "junk_ignored": 0, "last_digest_date": null}')
            self.assertEqual(StateStore(path).pages_since(0), 0)


if __name__ == "__main__":
    unittest.main()
