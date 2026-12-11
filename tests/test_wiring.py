"""Wiring: settings become runtime objects; --check-config finds setup problems."""
import argparse
import contextlib
import io
import os
import tempfile
import unittest
from datetime import time
from unittest import mock

from alfred.core.config import EXAMPLE_CONFIG, add_config_arguments, load_config, parse_config
from alfred.core.interfaces import Autonomy
from alfred.alerts.escalator import EscalatingChannel, Escalator
from alfred.core.registry import Registry
from alfred.core.state import StateStore
from alfred.skills.email_imap import EmailConfig
from alfred.speech.encode import OpusEncodingTTS
from alfred.speech.stt_whisper import WhisperSTT
from alfred.testing import FakeTool
from alfred.wiring import (
    check_setup,
    describe,
    escalation_policy,
    load_settings_or_exit,
    make_escalation,
    make_voice,
    monitor_config,
    orchestrator_config,
    send_limits,
    smtp_config,
    telegram_config,
    triage_rules,
    unknown_domains,
    write_example_config,
)

NTFY_ENV = {"ALFRED_NTFY_TOPIC": "alfred-" + "x" * 22}

GOOD_ENV = {
    "ALFRED_IMAP_HOST": "imap.gmail.com", "ALFRED_IMAP_USER": "me@gmail.com", "ALFRED_IMAP_PASSWORD": "pw",
    "ALFRED_TELEGRAM_TOKEN": "123:abc", "ALFRED_TELEGRAM_CHAT_ID": "42",
}


def cfg(raw=None, base=None):
    return parse_config(raw or {}, base or os.path.abspath(os.sep), frozenset())[0]


class Builders(unittest.TestCase):
    def test_orchestrator_config(self):
        c = cfg({"autonomy": {"default": "act_then_tell", "domains": {"email": "ask_everything"}},
                 "limits": {"never_email": ["a@x.com", "@y.com"], "max_steps": 4, "approval_timeout_seconds": 90}})
        o = orchestrator_config(c)
        self.assertEqual(o.autonomy, Autonomy.ACT_THEN_TELL)
        self.assertEqual(o.domain_overrides, {"email": Autonomy.ASK_EVERYTHING})
        self.assertEqual(o.blocked_targets, {"a@x.com", "@y.com"})
        self.assertEqual((o.max_steps, o.approval_timeout_s), (4, 90.0))

    def test_monitor_config_and_rules_and_limits(self):
        c = cfg({"email": {"poll_interval_seconds": 120, "backlog": 2, "quiet_hours": "22:00-07:00",
                           "digest_at": "07:30", "vip": ["a@x.com"], "ignore": ["@p.com"], "context": "student"},
                 "limits": {"max_sends_per_hour": 2, "max_sends_per_day": 6}})
        m = monitor_config(c)
        self.assertEqual((m.poll_interval_s, m.first_run_backlog, m.quiet_hours, m.digest_at),
                         (120.0, 2, (time(22, 0), time(7, 0)), time(7, 30)))
        r = triage_rules(c)
        self.assertEqual((r.vip_senders, r.ignore_senders, r.context), ({"a@x.com"}, {"@p.com"}, "student"))
        s = send_limits(c)
        self.assertEqual((s.per_hour, s.per_day), (2, 6))

    def test_defaults_give_the_same_objects_as_before_settings_existed(self):
        c = cfg()
        o = orchestrator_config(c)
        self.assertEqual((o.autonomy, o.blocked_targets, o.max_steps, o.approval_timeout_s),
                         (Autonomy.ASK_EXTERNAL, set(), 8, 300.0))
        self.assertEqual(monitor_config(c).poll_interval_s, 300.0)

    def test_telegram_settings_combine_environment_and_file(self):
        t = telegram_config(cfg({"telegram": {"drop_backlog_on_start": False}}), GOOD_ENV)
        self.assertEqual((t.chat_id, t.drop_backlog_on_start), (42, False))
        self.assertTrue(telegram_config(cfg(), GOOD_ENV).drop_backlog_on_start)

    def test_smtp_name_and_signature_prefer_the_file_but_fall_back_to_the_environment(self):
        imap = EmailConfig.from_env(GOOD_ENV)
        env = dict(GOOD_ENV, ALFRED_FROM_NAME="Env Name", ALFRED_SIGNATURE="Env sig")
        from_env = smtp_config(cfg(), imap, env)
        self.assertEqual((from_env.from_name, from_env.signature), ("Env Name", "Env sig"))
        from_file = smtp_config(cfg({"email": {"from_name": "File Name", "signature": "File sig"}}), imap, env)
        self.assertEqual((from_file.from_name, from_file.signature), ("File Name", "File sig"))

    def test_voice_engines_are_only_built_when_configured(self):
        self.assertEqual(make_voice(cfg()), (None, None))
        stt, tts = make_voice(cfg({"voice": {"stt_model": "small", "stt_device": "cpu", "tts_model": "v.onnx"}}))
        self.assertIsInstance(stt, WhisperSTT)
        self.assertIsInstance(tts, OpusEncodingTTS)

    def test_unknown_domain_overrides_are_found(self):
        registry = Registry()
        registry.register(FakeTool("email.read", domain="email"))
        c = cfg({"autonomy": {"domains": {"email": "full_auto", "calender": "full_auto"}}})
        self.assertEqual(unknown_domains(c, registry), ["calender"])


class Escalation(unittest.TestCase):
    def test_minutes_become_seconds_and_everything_is_carried_over(self):
        c = cfg({"escalation": {"enabled": True, "page_after_minutes": 3, "repeat_every_minutes": 2, "max_pages": 4,
                                "max_pages_per_hour": 9, "max_pages_per_day": 20, "quiet_hours": "22:00-07:00",
                                "message": "Hi.", "for_approvals": True, "approval_page_after_minutes": 1,
                                "approval_message": "Approve."},
                 "limits": {"approval_timeout_seconds": 600}})
        p = escalation_policy(c)
        self.assertEqual((p.page_after_s, p.repeat_every_s, p.max_pages, p.max_per_hour, p.max_per_day),
                         (180.0, 120.0, 4, 9, 20))
        self.assertEqual((p.quiet_hours, p.message, p.for_approvals, p.approval_page_after_s, p.approval_message),
                         ((time(22, 0), time(7, 0)), "Hi.", True, 60.0, "Approve."))

    def test_with_escalation_off_the_channel_is_returned_untouched(self):
        marker = object()
        channel, escalator = make_escalation(cfg(), marker, StateStore())
        self.assertIs(channel, marker)
        self.assertIsNone(escalator)

    def test_with_escalation_on_the_channel_is_wrapped(self):
        class Inner:
            name = "inner"
        channel, escalator = make_escalation(cfg({"escalation": {"enabled": True}}), Inner(), StateStore(), NTFY_ENV)
        self.assertIsInstance(channel, EscalatingChannel)
        self.assertIsInstance(escalator, Escalator)
        self.assertEqual(channel.name, "inner")

    def test_incomplete_ntfy_settings_are_an_error_not_silently_no_alarms(self):
        with self.assertRaises(ValueError) as cm:
            make_escalation(cfg({"escalation": {"enabled": True}}), object(), StateStore(), {})
        self.assertIn("ALFRED_NTFY_TOPIC", str(cm.exception))

    def test_a_pager_can_be_injected_for_tests_and_other_alert_services(self):
        pager = object()
        _, escalator = make_escalation(cfg({"escalation": {"enabled": True}}), object(), StateStore(), {}, pager)
        self.assertIs(escalator._pager, pager)

    def test_describe_mentions_escalation(self):
        self.assertIn("Escalation: off", describe(cfg(), None))
        text = describe(cfg({"escalation": {"enabled": True, "quiet_hours": "22:00-07:00"}}), None)
        for expected in ("Escalation: ENABLED (ntfy)", "within 5 min", "every 2 min up to 5 times", "15/hour and 40/day",
                         "quiet hours: 22:00-07:00", "approvals: no"):
            self.assertIn(expected, text)

    def test_check_setup_looks_for_the_topic_only_when_escalation_is_on(self):
        self.assertEqual(check_setup(cfg(), GOOD_ENV), [])
        found = check_setup(cfg({"escalation": {"enabled": True}}), GOOD_ENV)
        self.assertTrue(any(p.startswith("Escalation:") and "ALFRED_NTFY_TOPIC" in p for p in found))
        self.assertEqual(check_setup(cfg({"escalation": {"enabled": True}}), {**GOOD_ENV, **NTFY_ENV}), [])

    def test_a_guessable_topic_on_the_public_server_is_caught_by_check_setup(self):
        bad = {**GOOD_ENV, "ALFRED_NTFY_TOPIC": "alerts"}
        self.assertTrue(any("guessable" in p for p in check_setup(cfg({"escalation": {"enabled": True}}), bad)))


class Describe(unittest.TestCase):
    def test_a_summary_of_the_important_choices(self):
        c = cfg({"autonomy": {"default": "ask_everything", "domains": {"email": "act_then_tell"}},
                 "email": {"quiet_hours": "22:00-07:00", "vip": ["a@x.com"], "enable_replies": True},
                 "limits": {"never_email": ["@rival.example"]},
                 "voice": {"stt_model": "small", "tts_model": "/v/voice.onnx"}})
        text = describe(c, "/home/me/alfred.toml")
        for expected in ("/home/me/alfred.toml", "qwen3.8:27b", "ask_everything (overrides: email=act_then_tell)",
                         "quiet hours: 22:00-07:00", "1 VIP", "Replies: ENABLED", "5/hour", "@rival.example",
                         "You approve every reply", "'small'", "voice.onnx"):
            self.assertIn(expected, text)

    def test_replies_off_and_no_file(self):
        text = describe(cfg(), None)
        self.assertIn("Replies: disabled", text)
        self.assertIn("none (built-in defaults", text)
        self.assertIn("voice notes off; spoken replies off", text)


class CheckSetup(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def config(self, raw=None):
        return cfg(raw, self.dir.name)

    def test_a_complete_setup_has_no_problems(self):
        self.assertEqual(check_setup(self.config(), GOOD_ENV), [])

    def test_missing_credentials_are_listed_with_where_to_fix_them(self):
        found = check_setup(self.config(), {})
        self.assertEqual(len(found), 2)
        self.assertIn("check_email.py", found[0])
        self.assertIn("telegram_setup.py", found[1])

    def test_replies_need_a_resolvable_sending_server(self):
        env = dict(GOOD_ENV, ALFRED_IMAP_HOST="outlook.office365.com", ALFRED_IMAP_USER="me@corp.example")
        found = check_setup(self.config({"email": {"enable_replies": True}}), env)
        self.assertTrue(any("ALFRED_SMTP_HOST" in p for p in found))
        self.assertEqual(check_setup(self.config({"email": {"enable_replies": False}}), env), [])

    def test_voice_files_and_libraries(self):
        model = os.path.join(self.dir.name, "voice.onnx")
        c = self.config({"voice": {"tts_model": model}})
        self.assertTrue(any("not found" in p for p in check_setup(c, GOOD_ENV)))
        open(model, "wb").close()
        self.assertTrue(any("missing" in p and "voice.onnx.json" in p for p in check_setup(c, GOOD_ENV)))
        open(model + ".json", "w").close()
        with mock.patch("alfred.wiring.importlib.util.find_spec", return_value=None):
            found = check_setup(c, GOOD_ENV)
        self.assertTrue(any("piper-tts isn't installed" in p for p in found))
        with mock.patch("alfred.wiring.importlib.util.find_spec", return_value=object()):
            with mock.patch("alfred.wiring.ffmpeg_path", return_value="ffmpeg"):
                self.assertEqual(check_setup(c, GOOD_ENV), [])

    def test_speech_to_text_needs_its_library(self):
        with mock.patch("alfred.wiring.importlib.util.find_spec", return_value=None):
            with mock.patch("alfred.wiring.ffmpeg_path", return_value="ffmpeg"):
                found = check_setup(self.config({"voice": {"stt_model": "small"}}), GOOD_ENV)
        self.assertEqual(len(found), 1)
        self.assertIn("faster-whisper", found[0])

    def test_voice_without_ffmpeg_is_flagged(self):
        with mock.patch("alfred.wiring.importlib.util.find_spec", return_value=object()):
            with mock.patch("alfred.wiring.ffmpeg_path", return_value=None):
                found = check_setup(self.config({"voice": {"stt_model": "small"}}), GOOD_ENV)
        self.assertTrue(any("ffmpeg" in p for p in found))

    def test_a_missing_state_folder(self):
        c = self.config({"paths": {"state_file": os.path.join(self.dir.name, "nope", "state.json")}})
        self.assertTrue(any("folder doesn't exist" in p for p in check_setup(c, GOOD_ENV)))


def parse_args(*argv):
    parser = argparse.ArgumentParser()
    add_config_arguments(parser)
    return parser.parse_args(list(argv))


@contextlib.contextmanager
def working_folder():
    with tempfile.TemporaryDirectory() as folder:
        before = os.getcwd()
        os.chdir(folder)
        try:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ALFRED_CONFIG", None)
                yield folder
        finally:
            os.chdir(before)


class CommandLineHelpers(unittest.TestCase):
    def test_write_example_config_creates_the_file_once(self):
        with tempfile.TemporaryDirectory() as folder:
            path = write_example_config(folder)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read().replace("\r\n", "\n"), EXAMPLE_CONFIG)
            with self.assertRaises(FileExistsError):
                write_example_config(folder)

    def test_the_written_file_loads_cleanly(self):
        with tempfile.TemporaryDirectory() as folder:
            write_example_config(folder)
            loaded = load_config(env={}, cwd=folder)
            self.assertEqual(loaded.warnings, [])

    def test_init_config_writes_the_file_and_exits_successfully(self):
        with working_folder() as folder, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                load_settings_or_exit(parse_args("--init-config"))
            self.assertEqual(cm.exception.code, 0)
            self.assertTrue(os.path.isfile(os.path.join(folder, "alfred.toml")))

    def test_init_config_never_overwrites(self):
        with working_folder() as folder:
            path = os.path.join(folder, "alfred.toml")
            with open(path, "w") as f:
                f.write("# mine\n")
            with self.assertRaises(SystemExit) as cm:
                load_settings_or_exit(parse_args("--init-config"))
            self.assertIn("won't overwrite", str(cm.exception.code))
            with open(path) as f:
                self.assertEqual(f.read(), "# mine\n")

    def test_config_problems_exit_with_code_2_and_list_everything(self):
        with working_folder(), contextlib.redirect_stderr(io.StringIO()) as err:
            with open("alfred.toml", "w") as f:
                f.write('[autonomy]\ndefault = "yolo"\n[email]\nbacklog = -5\n')
            with self.assertRaises(SystemExit) as cm:
                load_settings_or_exit(parse_args())
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("2 problems", err.getvalue())

    def test_a_good_start_returns_the_settings_and_prints_notes(self):
        with working_folder(), contextlib.redirect_stdout(io.StringIO()) as out:
            with open("alfred.toml", "w") as f:
                f.write('[autonomy]\ndefault = "full_auto"\n')
            loaded = load_settings_or_exit(parse_args("--model", "tiny"))
        self.assertEqual((loaded.config.autonomy.default, loaded.config.model.name), (Autonomy.FULL_AUTO, "tiny"))
        self.assertIn("Note: autonomy:", out.getvalue())

    def test_check_config_reports_and_sets_the_exit_code(self):
        with working_folder(), contextlib.redirect_stdout(io.StringIO()) as out:
            with mock.patch("alfred.wiring.check_setup", return_value=["Something is missing"]):
                with self.assertRaises(SystemExit) as cm:
                    load_settings_or_exit(parse_args("--check-config"))
            self.assertEqual(cm.exception.code, 1)
            with mock.patch("alfred.wiring.check_setup", return_value=[]):
                with self.assertRaises(SystemExit) as cm:
                    load_settings_or_exit(parse_args("--check-config"))
            self.assertEqual(cm.exception.code, 0)
        self.assertIn("Setup problems", out.getvalue())
        self.assertIn("Something is missing", out.getvalue())
        self.assertIn("Everything looks good.", out.getvalue())


if __name__ == "__main__":
    unittest.main()
