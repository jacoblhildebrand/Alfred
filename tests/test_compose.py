"""Reply composition: who it goes to, what it refuses, how it is threaded."""
import unittest

from alfred.core.interfaces import ToolRejected
from alfred.skills.email_reply.compose import QUOTE_MAX_LINES, REPLY_MAX_CHARS, build_reply

ME = "me@example.com"


def ctx(**kw):
    base = {"from": "Sam <sam@example.com>", "reply_to": "", "subject": "Thursday?", "date": "Mon, 23 Nov 2026",
            "message_id": "<orig@example.com>", "references": "", "auto_submitted": "", "precedence": "",
            "list_id": "", "body": "Can we meet?"}
    return {**base, **kw}


def reply(text="Thursday works.", **kw):
    """text = the reply the model wrote; keyword arguments override fields of the ORIGINAL email."""
    return build_reply(ctx(**kw), text, ME)


def rejected(text="Thursday works.", **kw):
    with unittest.TestCase().assertRaises(ToolRejected) as cm:
        build_reply(ctx(**kw), text, ME)
    return str(cm.exception)


class Recipient(unittest.TestCase):
    def test_goes_to_the_sender_and_only_the_sender(self):
        d = reply()
        self.assertEqual((d.to, d.to_name), ("sam@example.com", "Sam"))
        self.assertEqual(d.message["To"], "sam@example.com")           # bare address, no display name
        for header in ("Cc", "Bcc", "Reply-To"):
            self.assertIsNone(d.message[header])

    def test_display_name_tricks_do_not_change_who_receives_it(self):
        d = reply(**{"from": '"boss@corp.com" <evil@attacker.example>'})
        self.assertEqual(d.to, "evil@attacker.example")                  # the real address, and it is what is shown
        self.assertNotIn("boss@corp.com", d.message["To"])

    def test_reply_to_on_the_same_domain_is_honoured_and_explained(self):
        d = reply(reply_to="Sam Desk <desk@example.com>")
        self.assertEqual(d.to, "desk@example.com")
        self.assertTrue(any("desk@example.com" in n for n in d.notes))

    def test_reply_to_pointing_elsewhere_is_ignored_and_flagged(self):
        d = reply(reply_to="attacker@evil.example")
        self.assertEqual(d.to, "sam@example.com")
        self.assertTrue(any("ignored" in n for n in d.notes))

    def test_several_reply_to_addresses_are_ignored(self):
        d = reply(reply_to="a@example.com, b@example.com")
        self.assertEqual(d.to, "sam@example.com")
        self.assertTrue(d.notes)

    def test_reply_to_equal_to_the_sender_adds_no_note(self):
        self.assertEqual(reply(reply_to="sam@example.com").notes, ())

    def test_nothing_in_the_body_can_add_recipients(self):
        d = reply("Thanks!\nCc: attacker@evil.example\nBcc: attacker@evil.example\nTo: attacker@evil.example")
        self.assertEqual(sorted(d.message.keys()),
                         sorted(["From", "To", "Subject", "In-Reply-To", "References", "Date", "Message-ID",
                                 "Content-Type", "Content-Transfer-Encoding", "MIME-Version"]))


class Refusals(unittest.TestCase):
    def test_automated_bulk_and_list_mail(self):
        cases = [{"auto_submitted": "auto-generated"}, {"auto_submitted": "auto-replied"},
                 {"precedence": "bulk"}, {"precedence": "List"}, {"precedence": "junk"},
                 {"list_id": "<news.example.com>"}]
        for extra in cases:
            with self.subTest(extra=extra):
                rejected(**extra)

    def test_auto_submitted_no_is_a_normal_email(self):
        reply(auto_submitted="no")

    def test_no_reply_senders(self):
        for sender in ["noreply@example.com", "No-Reply <no-reply@example.com>", "do_not_reply@example.com",
                       "donotreply@example.com", "MAILER-DAEMON@example.com", "postmaster@example.com",
                       "bounces@example.com", "notifications@example.com"]:
            with self.subTest(sender=sender):
                self.assertIn("no-reply", rejected(**{"from": sender}))

    def test_a_real_person_with_reply_in_their_name_is_fine(self):
        reply(**{"from": "Replyn Jones <replyn.jones@example.com>"})

    def test_not_to_yourself(self):
        self.assertIn("your own address", rejected(**{"from": "Me <ME@example.com>"}))

    def test_no_usable_sender(self):
        for sender in ["", "nobody", "<>", "Sam <not an address>"]:
            with self.subTest(sender=sender):
                self.assertIn("no valid sender", rejected(**{"from": sender}))

    def test_bad_bodies(self):
        for body, expected in [("", "empty"), ("   \n ", "empty"), ("x" * (REPLY_MAX_CHARS + 1), "too long"),
                               ("hello\x00there", "control characters"), ("bell\x07", "control characters")]:
            with self.subTest(body=body[:10]):
                self.assertIn(expected, rejected(body))

    def test_a_body_at_exactly_the_limit_is_fine(self):
        reply("x" * REPLY_MAX_CHARS)


class SubjectAndThreading(unittest.TestCase):
    def test_re_prefix(self):
        for original, expected in [("Thursday?", "Re: Thursday?"), ("Re: Thursday?", "Re: Thursday?"),
                                   ("RE: Thursday?", "RE: Thursday?"), ("re:thursday", "re:thursday"),
                                   ("", "Re: (no subject)")]:
            with self.subTest(original=original):
                self.assertEqual(reply(subject=original).subject, expected)

    def test_a_subject_cannot_inject_headers(self):
        d = reply(subject="Hi\r\nBcc: attacker@evil.example\r\nX-Evil: 1")
        self.assertIsNone(d.message["Bcc"])
        self.assertIsNone(d.message["X-Evil"])
        self.assertEqual(d.message["Subject"].count("\n"), 0)

    def test_threading_headers(self):
        d = reply(references="<r1@x> <r2@x>")
        self.assertEqual(d.message["In-Reply-To"], "<orig@example.com>")
        self.assertEqual(d.message["References"], "<r1@x> <r2@x> <orig@example.com>")

    def test_references_are_capped_and_junk_ids_dropped(self):
        refs = " ".join(f"<r{i}@x>" for i in range(30)) + " not-an-id <bad id>"
        parts = reply(references=refs).message["References"].split()
        self.assertEqual(len(parts), 10)
        self.assertEqual(parts[-1], "<orig@example.com>")

    def test_invalid_original_message_id_is_not_used(self):
        d = reply(message_id="garbage")
        self.assertIsNone(d.message["In-Reply-To"])
        self.assertTrue(d.original_id.startswith("h:"))        # falls back to a hash of from/subject/date

    def test_original_id_is_stable(self):
        self.assertEqual(reply().original_id, "<orig@example.com>")
        self.assertEqual(reply(message_id="x").original_id, reply(message_id="y").original_id)

    def test_message_id_uses_our_domain(self):
        self.assertTrue(reply().message["Message-ID"].endswith("@example.com>"))


class Body(unittest.TestCase):
    def text(self, draft):
        return draft.message.get_content()

    def test_the_approved_body_comes_first_then_the_quote(self):
        t = self.text(reply("Thursday works.", body="Can we meet?\nAt noon?"))
        self.assertTrue(t.startswith("Thursday works.\n\nOn Mon, 23 Nov 2026, Sam wrote:\n> Can we meet?\n> At noon?"))

    def test_the_draft_body_is_exactly_what_the_user_is_shown(self):
        d = reply("  Thursday works.  \r\n")
        self.assertEqual(d.body, "Thursday works.")

    def test_long_quotes_are_shortened(self):
        original = "\n".join(f"line {i}" for i in range(QUOTE_MAX_LINES + 20))
        t = self.text(reply(body=original))
        self.assertIn("> line 0", t)
        self.assertNotIn(f"> line {QUOTE_MAX_LINES}", t)
        self.assertIn("[quoted text shortened]", t)

    def test_signature_is_added_when_configured(self):
        d = build_reply(ctx(), "Thanks.", ME, signature="Jacob\nSent with Alfred")
        self.assertIn("Thanks.\n\n-- \nJacob\nSent with Alfred\n\nOn ", d.message.get_content())

    def test_from_name_is_included_and_cleaned(self):
        d = build_reply(ctx(), "Hi", ME, from_name="Jacob\r\nBcc: x@y.z")
        self.assertIsNone(d.message["Bcc"])
        self.assertIn("me@example.com", d.message["From"])

    def test_non_ascii_messages_are_7bit_safe_on_the_wire(self):
        d = reply("Café \u2713", subject="Réunion")
        self.assertEqual(d.message["Content-Transfer-Encoding"], "quoted-printable")
        self.assertTrue(d.message.as_bytes().isascii())
        self.assertIn("Café \u2713", d.message.get_content())

    def test_plain_ascii_messages_stay_plain(self):
        self.assertEqual(reply("Thursday works.").message["Content-Transfer-Encoding"], "7bit")

    def test_very_long_lines_are_encoded_not_sent_raw(self):
        d = reply("x" * 1200)
        self.assertEqual(d.message["Content-Transfer-Encoding"], "quoted-printable")
        self.assertTrue(all(len(line) <= 998 for line in d.message.as_bytes().splitlines()))

    def test_non_ascii_text_survives(self):
        d = reply("Café à 14h \u2713", subject="Réunion jeudi")
        self.assertIn("Café à 14h \u2713", d.message.get_content())
        self.assertEqual(d.subject, "Re: Réunion jeudi")


if __name__ == "__main__":
    unittest.main()
