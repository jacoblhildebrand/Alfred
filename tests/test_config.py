"""Settings file: parsing, validation, secrets, loading, command-line overrides."""
import argparse
import dataclasses
import os
import tempfile
import tomllib
import unittest
from datetime import time

from alfred.app import VOICE_MODES as APP_VOICE_MODES
from alfred.core.config import (
    AUTONOMY_NAMES,
    EXAMPLE_CONFIG,
    VOICE_MODES,
    AlfredConfig,
    ConfigError,
    PathSettings,
    add_config_arguments,
    find_config_path,
    load_config,
    overrides_from_args,
    parse_config,
)
from alfred.core.interfaces import Autonomy

BASE = os.path.join(os.sep, "base")


def parse(raw, **kw):
    return parse_config(raw, kw.pop("base", BASE), **kw)


def problems(raw):
    try:
        parse(raw)
    except ConfigError as exc:
        return exc.problems
    raise AssertionError(f"expected {raw!r} to be rejected")


def toml(text):
    return tomllib.loads(text)


class Defaults(unittest.TestCase):
    def expected_defaults(self):
        return dataclasses.replace(AlfredConfig(), paths=PathSettings(os.path.join(BASE, "alfred_state.json")))

    def test_an_empty_file_gives_the_defaults(self):
        cfg, warnings = parse({})
        self.assertEqual((cfg, warnings), (self.expected_defaults(), []))

    def test_the_example_file_parses_to_exactly_the_defaults(self):
        cfg, warnings = parse(toml(EXAMPLE_CONFIG))
        self.assertEqual((cfg, warnings), (self.expected_defaults(), []))

    def test_the_example_file_in_the_repo_matches_the_built_in_text(self):
        path = os.path.join(os.path.dirname(__file__), "..", "alfred.toml.example")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read().replace("\r\n", "\n"), EXAMPLE_CONFIG)

    def test_choices_match_the_rest_of_the_program(self):
        self.assertEqual(VOICE_MODES, APP_VOICE_MODES)
        self.assertEqual(AUTONOMY_NAMES, tuple(a.value for a in Autonomy))

    def test_the_example_is_plain_ascii(self):
        self.assertTrue(EXAMPLE_CONFIG.isascii())


class Rejections(unittest.TestCase):
    CASES = [
        ({"model": {"name": 5}}, "must be text in quotes"),
        ({"model": {"name": ""}}, "must not be empty"),
        ({"model": {"base_url": "localhost:11434"}}, "must start with http"),
        ({"model": "qwen"}, "must be a section"),
        ({"autonomy": {"default": "yolo"}}, "must be one of"),
        ({"autonomy": {"domains": {"Email": "full_auto"}}}, "lowercase"),
        ({"autonomy": {"domains": {"email": "nope"}}}, "must be one of"),
        ({"autonomy": {"domains": "full_auto"}}, "must be a section"),
        ({"limits": {"max_sends_per_hour": "5"}}, "whole number"),
        ({"limits": {"max_sends_per_hour": 5.5}}, "whole number"),
        ({"limits": {"max_sends_per_hour": True}}, "whole number"),
        ({"limits": {"max_sends_per_hour": -1}}, "between 0 and"),
        ({"limits": {"max_steps": 0}}, "between 1 and"),
        ({"limits": {"approval_timeout_seconds": 5}}, "between 30 and"),
        ({"limits": {"never_email": "a@b.com"}}, "must be a list"),
        ({"limits": {"never_email": ["a@b.com", 5]}}, "item 2"),
        ({"limits": {"never_email": ["Sam <sam@x.com>"]}}, "full address"),
        ({"limits": {"max_sends_per_hour": 30, "max_sends_per_day": 10}}, "daily limit"),
        ({"email": {"enable_replies": "yes"}}, "true or false"),
        ({"email": {"quiet_hours": "late"}}, 'like "22:00-07:00"'),
        ({"email": {"quiet_hours": "22:00-22:00"}}, "same time"),
        ({"email": {"quiet_hours": ["22:00"]}}, 'like "22:00-07:00"'),
        ({"email": {"digest_at": "25:00"}}, 'like "08:00"'),
        ({"email": {"digest_at": 8}}, 'like "08:00"'),
        ({"email": {"poll_interval_seconds": 5}}, "between 10 and"),
        ({"email": {"backlog": 100}}, "between 0 and"),
        ({"email": {"from_name": "a\nb"}}, "single line"),
        ({"email": {"context": "x" * 3000}}, "too long"),
        ({"email": {"vip": ["not an address"]}}, "full address"),
        ({"voice": {"stt_device": "tpu"}}, "must be one of"),
        ({"voice": {"replies": "loud"}}, "must be one of"),
        ({"voice": {"replies": 5}}, "must be text"),
        ({"telegram": {"drop_backlog_on_start": "true"}}, "true or false"),
        ({"paths": {"state_file": ""}}, "must not be empty"),
    ]

    def test_each_mistake_is_rejected_with_a_helpful_message(self):
        for raw, fragment in self.CASES:
            with self.subTest(raw=raw):
                self.assertTrue(any(fragment in p for p in problems(raw)), problems(raw))

    def test_unknown_settings_suggest_the_closest_name(self):
        self.assertTrue(any("did you mean 'model'" in p for p in problems({"modle": {}})))
        self.assertTrue(any("did you mean 'poll_interval_seconds'" in p
                            for p in problems({"email": {"poll_interval": 60}})))

    def test_unknown_settings_without_a_close_match_still_fail(self):
        found = problems({"email": {"zzzzzz": 1}})
        self.assertTrue(any("not a known setting" in p and "did you mean" not in p for p in found))

    def test_every_problem_is_reported_at_once(self):
        found = problems({"model": {"nam": "x"}, "autonomy": {"default": "yolo"}, "email": {"backlog": -1},
                          "voice": {"replies": 5}})
        self.assertGreaterEqual(len(found), 4)
        message = str(ConfigError(found, "alfred.toml"))
        self.assertTrue(message.startswith(f"{len(found)} problems in alfred.toml:"))
        for p in found:
            self.assertIn(p, message)

    def test_one_problem_reads_naturally(self):
        self.assertTrue(str(ConfigError(["x"])).startswith("1 problem in the settings:"))


class Accepts(unittest.TestCase):
    def test_every_section_is_read(self):
        cfg, _ = parse(toml("""
            [model]
            name = "qwen3.5:9b"
            base_url = "http://gpu-box:11434/v1"
            [autonomy]
            default = "act_then_tell"
            [autonomy.domains]
            email = "ask_everything"
            calendar = "full_auto"
            [limits]
            max_sends_per_hour = 2
            max_sends_per_day = 8
            never_email = ["boss@corp.example", "@competitor.example"]
            approval_timeout_seconds = 120
            max_steps = 5
            [email]
            poll_interval_seconds = 60
            backlog = 3
            vip = ["boss@corp.example"]
            ignore = ["@promo.example"]
            quiet_hours = "22:30-07:15"
            digest_at = "07:45"
            context = "I am a student."
            enable_replies = true
            from_name = "Jacob"
            signature = "Sent with Alfred"
            [telegram]
            drop_backlog_on_start = false
            [voice]
            stt_model = "small"
            stt_device = "cpu"
            stt_language = "en"
            replies = "always"
        """))
        self.assertEqual((cfg.model.name, cfg.model.base_url), ("qwen3.5:9b", "http://gpu-box:11434/v1"))
        self.assertEqual(cfg.autonomy.default, Autonomy.ACT_THEN_TELL)
        self.assertEqual(cfg.autonomy.domains, {"email": Autonomy.ASK_EVERYTHING, "calendar": Autonomy.FULL_AUTO})
        self.assertEqual((cfg.limits.max_sends_per_hour, cfg.limits.max_sends_per_day, cfg.limits.max_steps), (2, 8, 5))
        self.assertEqual(cfg.limits.never_email, ["boss@corp.example", "@competitor.example"])
        self.assertEqual(cfg.limits.approval_timeout_seconds, 120)
        self.assertEqual((cfg.email.poll_interval_seconds, cfg.email.backlog), (60, 3))
        self.assertEqual(cfg.email.quiet_hours, (time(22, 30), time(7, 15)))
        self.assertEqual(cfg.email.digest_at, time(7, 45))
        self.assertTrue(cfg.email.enable_replies)
        self.assertEqual((cfg.email.from_name, cfg.email.signature, cfg.email.context), ("Jacob", "Sent with Alfred", "I am a student."))
        self.assertFalse(cfg.telegram.drop_backlog_on_start)
        self.assertEqual((cfg.voice.stt_model, cfg.voice.stt_device, cfg.voice.stt_language, cfg.voice.replies),
                         ("small", "cpu", "en", "always"))

    def test_toml_time_literals_and_two_item_lists_work_too(self):
        cfg, _ = parse(toml('[email]\ndigest_at = 08:30:00\nquiet_hours = ["22:00", "07:00"]\n'))
        self.assertEqual((cfg.email.digest_at, cfg.email.quiet_hours), (time(8, 30), (time(22, 0), time(7, 0))))

    def test_addresses_are_lowercased_and_deduplicated(self):
        cfg, _ = parse({"email": {"vip": ["Boss@Corp.com", "boss@corp.com", "@School.EDU"]}})
        self.assertEqual(cfg.email.vip, ["boss@corp.com", "@school.edu"])

    def test_choices_are_case_insensitive(self):
        cfg, _ = parse({"autonomy": {"default": "ASK_EVERYTHING"}, "voice": {"replies": "Mirror"}})
        self.assertEqual((cfg.autonomy.default, cfg.voice.replies), (Autonomy.ASK_EVERYTHING, "mirror"))

    def test_multi_line_text_is_kept(self):
        cfg, _ = parse(toml('[email]\nsignature = """Jacob\nBYU-Idaho"""\ncontext = "x"\n'))
        self.assertEqual(cfg.email.signature, "Jacob\nBYU-Idaho")

    def test_empty_optional_text_means_not_set(self):
        cfg, _ = parse({"voice": {"stt_model": "", "tts_model": "", "stt_language": ""}})
        self.assertEqual((cfg.voice.stt_model, cfg.voice.tts_model, cfg.voice.stt_language), (None, None, None))

    def test_file_paths_are_resolved_against_the_settings_folder(self):
        cfg, _ = parse({"voice": {"tts_model": "voices/a.onnx"}, "paths": {"state_file": "data/state.json"}},
                       base=os.path.join(os.sep, "home", "jacob", "alfred"))
        self.assertEqual(cfg.voice.tts_model, os.path.normpath("/home/jacob/alfred/voices/a.onnx"))
        self.assertEqual(cfg.paths.state_file, os.path.normpath("/home/jacob/alfred/data/state.json"))

    def test_absolute_paths_are_left_alone(self):
        absolute = os.path.abspath(os.path.join(os.sep, "voices", "a.onnx"))
        cfg, _ = parse({"voice": {"tts_model": absolute}})
        self.assertEqual(cfg.voice.tts_model, os.path.normpath(absolute))


class WindowsPaths(unittest.TestCase):
    """TOML treats backslashes in "double quotes" as escapes: \\t is a tab."""

    def test_a_path_whose_backslash_became_a_tab_is_caught(self):
        raw = toml(r'[voice]' + "\n" + r'tts_model = "C:\temp\bin.onnx"')
        for section, key in (("voice", "tts_model"),):
            self.assertIn("\t", raw[section][key])               # tomllib really did turn \t into a tab
        found = problems(raw)
        self.assertTrue(any("forward slashes" in p for p in found))

    def test_the_state_file_gets_the_same_protection(self):
        found = problems({"paths": {"state_file": "C:\temp\state.json"}})
        self.assertTrue(any("state_file" in p and "forward slashes" in p for p in found))

    def test_a_bad_escape_is_explained_when_the_file_is_loaded(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "alfred.toml"), "w") as f:
                f.write('[voice]\ntts_model = "C:\\voices\\a.onnx"\n'.replace("\\\\", "\\"))
            with self.assertRaises(ConfigError) as cm:
                load_config(env={}, cwd=folder)
        self.assertIn("forward slashes", str(cm.exception))

    def test_forward_slashes_and_single_quotes_both_work(self):
        for text in ('[voice]\ntts_model = "C:/voices/a.onnx"\n', "[voice]\ntts_model = 'C:\\voices\\a.onnx'\n"):
            with self.subTest(text=text):
                cfg_, _ = parse(toml(text))
                self.assertIn("voices", cfg_.voice.tts_model)


class EscalationSettingsTests(unittest.TestCase):
    def test_defaults_are_off_and_conservative(self):
        e = parse({})[0].escalation
        self.assertEqual((e.enabled, e.method, e.page_after_minutes, e.repeat_every_minutes, e.max_pages,
                          e.max_pages_per_hour, e.max_pages_per_day, e.for_approvals),
                         (False, "ntfy", 5, 2, 5, 15, 40, False))
        self.assertNotIn("private", e.message.lower())

    def test_every_setting_is_read(self):
        e = parse(toml("""
            [escalation]
            enabled = true
            method = "ntfy"
            page_after_minutes = 3
            repeat_every_minutes = 1
            max_pages = 8
            max_pages_per_hour = 20
            max_pages_per_day = 50
            quiet_hours = "23:00-06:30"
            message = "Jacob, this is Alfred. Open Telegram."
            for_approvals = true
            approval_page_after_minutes = 1
            approval_message = "Alfred needs you."
        """))[0].escalation
        self.assertEqual((e.enabled, e.method, e.page_after_minutes, e.repeat_every_minutes, e.max_pages),
                         (True, "ntfy", 3, 1, 8))
        self.assertEqual((e.max_pages_per_hour, e.max_pages_per_day, e.quiet_hours, e.for_approvals),
                         (20, 50, (time(23, 0), time(6, 30)), True))
        self.assertEqual((e.message, e.approval_message), ("Jacob, this is Alfred. Open Telegram.", "Alfred needs you."))

    def test_mistakes_are_rejected(self):
        cases = [
            ({"escalation": {"enabled": "yes"}}, "true or false"),
            ({"escalation": {"method": "carrier-pigeon"}}, "must be one of: ntfy"),
            ({"escalation": {"page_after_minutes": 0}}, "between 1 and"),
            ({"escalation": {"repeat_every_minutes": 0}}, "between 1 and"),
            ({"escalation": {"repeat_every_minutes": 61}}, "between 1 and"),
            ({"escalation": {"max_pages": 0}}, "between 1 and"),
            ({"escalation": {"max_pages": 21}}, "between 1 and"),
            ({"escalation": {"max_pages_per_hour": 0}}, "between 1 and"),
            ({"escalation": {"max_pages_per_hour": 50, "max_pages_per_day": 40}}, "daily limit"),
            ({"escalation": {"max_pages_per_hour": 99}}, "between 1 and 60"),
            ({"escalation": {"message": ""}}, "must not be empty"),
            ({"escalation": {"message": "line one\nline two"}}, "single line"),
            ({"escalation": {"message": "x" * 201}}, "too long"),
            ({"escalation": {"quiet_hours": "late"}}, 'like "22:00-07:00"'),
            ({"escalation": {"enabeld": True}}, "did you mean 'enabled'"),
            ({"calls": {"enabled": True}}, "not a known setting"),            # the old section name
        ]
        for raw, fragment in cases:
            with self.subTest(raw=raw):
                self.assertTrue(any(fragment in p for p in problems(raw)), problems(raw))

    def test_an_approval_alarm_must_come_before_the_approval_expires(self):
        found = problems({"escalation": {"for_approvals": True, "approval_page_after_minutes": 5}})
        self.assertTrue(any("shorter than limits.approval_timeout_seconds" in p for p in found))
        parse({"escalation": {"for_approvals": True, "approval_page_after_minutes": 5},
               "limits": {"approval_timeout_seconds": 600}})
        parse({"escalation": {"for_approvals": False, "approval_page_after_minutes": 5}})     # irrelevant when off

    def test_escalation_without_quiet_hours_gets_a_note(self):
        self.assertTrue(any("quiet_hours" in w for w in parse({"escalation": {"enabled": True}})[1]))
        self.assertFalse(any("quiet_hours" in w for w in
                             parse({"escalation": {"enabled": True, "quiet_hours": "22:00-07:00"}})[1]))
        self.assertEqual(parse({})[1], [])

    def test_the_enable_flag_is_a_command_line_override(self):
        parser = argparse.ArgumentParser()
        add_config_arguments(parser)
        self.assertEqual(overrides_from_args(parser.parse_args(["--enable-escalation"])),
                         {"escalation": {"enabled": True}})
        self.assertEqual(overrides_from_args(parser.parse_args([])), {})


class Secrets(unittest.TestCase):
    def test_secret_looking_keys_are_rejected_anywhere(self):
        for raw in [{"password": "x"}, {"email": {"imap_password": "x"}}, {"telegram": {"Bot_Token": "x"}},
                    {"model": {"api_key": "x"}}, {"secret": "x"}, {"voice": {"nested": {"passwd": "x"}}}]:
            with self.subTest(raw=raw):
                found = problems(raw)
                self.assertTrue(any("secrets don't belong" in p for p in found))

    def test_a_secret_key_is_reported_once_not_twice(self):
        self.assertEqual(len(problems({"telegram": {"bot_token": "x"}})), 1)

    def test_a_pasted_telegram_token_is_caught_under_any_key(self):
        token = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw0"
        found = problems({"email": {"context": f"my bot is {token}"}})
        self.assertTrue(any("Telegram bot token" in p for p in found))
        self.assertFalse(any(token in p for p in found))                 # and the message never echoes it

    def test_ordinary_text_with_digits_and_colons_is_fine(self):
        parse({"email": {"context": "Class starts at 10:30, room 4:12, call 555:1234"}})


class Warnings(unittest.TestCase):
    def test_vip_and_ignore_overlap(self):
        _, warnings = parse({"email": {"vip": ["a@x.com"], "ignore": ["a@x.com", "@spam.example"]}})
        self.assertTrue(any("both vip and ignore" in w for w in warnings))

    def test_digest_inside_quiet_hours(self):
        _, warnings = parse({"email": {"quiet_hours": "22:00-09:00", "digest_at": "08:00"}})
        self.assertTrue(any("digest_at falls inside quiet_hours" in w for w in warnings))

    def test_full_autonomy_explains_that_email_still_asks(self):
        for level in ("act_then_tell", "full_auto"):
            with self.subTest(level=level):
                _, warnings = parse({"autonomy": {"default": level}})
                self.assertTrue(any("still asks" in w for w in warnings))

    def test_cautious_autonomy_has_no_warning(self):
        self.assertEqual(parse({"autonomy": {"default": "ask_everything"}})[1], [])


class Loading(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cwd = self.dir.name

    def write(self, text, name="alfred.toml", folder=None):
        folder = folder or self.cwd
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_no_file_means_defaults(self):
        loaded = load_config(env={}, cwd=self.cwd)
        self.assertIsNone(loaded.path)
        self.assertEqual(loaded.config.model.name, "qwen3.8:27b")
        self.assertEqual(loaded.config.paths.state_file, os.path.join(self.cwd, "alfred_state.json"))

    def test_the_file_in_the_current_folder_is_found(self):
        path = self.write('[model]\nname = "tiny"\n')
        loaded = load_config(env={}, cwd=self.cwd)
        self.assertEqual((loaded.path, loaded.config.model.name), (path, "tiny"))

    def test_explicit_path_beats_the_environment_beats_the_current_folder(self):
        self.write('[model]\nname = "cwd"\n')
        env_file = self.write('[model]\nname = "env"\n', "env.toml")
        explicit = self.write('[model]\nname = "explicit"\n', "explicit.toml")
        self.assertEqual(load_config(explicit, env={"ALFRED_CONFIG": env_file}, cwd=self.cwd).config.model.name, "explicit")
        self.assertEqual(load_config(None, env={"ALFRED_CONFIG": env_file}, cwd=self.cwd).config.model.name, "env")
        self.assertEqual(load_config(None, env={}, cwd=self.cwd).config.model.name, "cwd")

    def test_a_named_file_that_does_not_exist_is_an_error(self):
        with self.assertRaises(ConfigError) as cm:
            find_config_path("nope.toml", {}, self.cwd)
        self.assertIn("--config", str(cm.exception))
        with self.assertRaises(ConfigError) as cm:
            find_config_path(None, {"ALFRED_CONFIG": "nope.toml"}, self.cwd)
        self.assertIn("ALFRED_CONFIG", str(cm.exception))

    def test_relative_paths_follow_the_file_not_the_working_folder(self):
        folder = os.path.join(self.cwd, "project")
        path = self.write('[voice]\ntts_model = "voices/a.onnx"\n', folder=folder)
        loaded = load_config(path, env={}, cwd=os.path.join(self.cwd, "elsewhere"))
        self.assertEqual(loaded.config.voice.tts_model, os.path.join(folder, "voices", "a.onnx"))

    def test_invalid_toml_is_explained_with_the_file_name(self):
        path = self.write("[model\nname = ")
        with self.assertRaises(ConfigError) as cm:
            load_config(env={}, cwd=self.cwd)
        self.assertIn("isn't valid TOML", str(cm.exception))
        self.assertIn(path, str(cm.exception))

    def test_validation_errors_name_the_file(self):
        path = self.write('[autonomy]\ndefault = "yolo"\n')
        with self.assertRaises(ConfigError) as cm:
            load_config(env={}, cwd=self.cwd)
        self.assertTrue(str(cm.exception).startswith(f"1 problem in {path}:"))

    def test_a_file_with_a_secret_is_refused(self):
        self.write('[email]\npassword = "hunter2"\n')
        with self.assertRaises(ConfigError) as cm:
            load_config(env={}, cwd=self.cwd)
        self.assertNotIn("hunter2", str(cm.exception))

    def test_overrides_replace_file_values_and_leave_the_rest(self):
        self.write('[model]\nname = "file-model"\n[email]\nvip = ["a@x.com"]\nbacklog = 2\n')
        loaded = load_config(overrides={"model": {"name": "cli-model"}, "email": {"vip": ["b@x.com"]}},
                             env={}, cwd=self.cwd)
        self.assertEqual(loaded.config.model.name, "cli-model")
        self.assertEqual(loaded.config.email.vip, ["b@x.com"])              # replaced, not merged
        self.assertEqual(loaded.config.email.backlog, 2)                     # untouched

    def test_overrides_are_validated_and_say_where_they_came_from(self):
        with self.assertRaises(ConfigError) as cm:
            load_config(overrides={"autonomy": {"default": "yolo"}}, env={}, cwd=self.cwd)
        self.assertIn("came from the command line", str(cm.exception))
        self.write('[autonomy]\ndefault = "yolo"\n')
        with self.assertRaises(ConfigError) as cm:
            load_config(env={}, cwd=self.cwd)
        self.assertNotIn("command line", str(cm.exception))


class CommandLine(unittest.TestCase):
    def parse(self, *argv):
        parser = argparse.ArgumentParser()
        add_config_arguments(parser)
        return parser.parse_args(list(argv))

    def test_only_flags_that_were_given_become_overrides(self):
        self.assertEqual(overrides_from_args(self.parse()), {})
        args = self.parse("--model", "m", "--interval", "60", "--vip", "a@x.com", "--vip", "b@x.com",
                          "--enable-replies", "--voice-replies", "never", "--autonomy", "full_auto",
                          "--max-sends-per-hour", "2", "--never-email", "@x.com", "--quiet", "22:00-07:00")
        self.assertEqual(overrides_from_args(args), {
            "model": {"name": "m"}, "autonomy": {"default": "full_auto"},
            "email": {"poll_interval_seconds": 60, "vip": ["a@x.com", "b@x.com"], "enable_replies": True,
                      "quiet_hours": "22:00-07:00"},
            "limits": {"max_sends_per_hour": 2, "never_email": ["@x.com"]},
            "voice": {"replies": "never"},
        })

    def test_enable_replies_is_only_an_override_when_given(self):
        self.assertNotIn("email", overrides_from_args(self.parse("--model", "m")))

    def test_paths_on_the_command_line_are_relative_to_where_you_run_it(self):
        args = self.parse("--tts-model", "voices/a.onnx", "--state", "s.json")
        out = overrides_from_args(args, cwd=os.path.abspath(os.sep + "here"))
        self.assertEqual(out["voice"]["tts_model"], os.path.abspath(os.path.join(os.sep, "here", "voices", "a.onnx")))
        self.assertEqual(out["paths"]["state_file"], os.path.abspath(os.path.join(os.sep, "here", "s.json")))

    def test_bad_choices_are_rejected_by_the_parser(self):
        with self.assertRaises(SystemExit):
            self.parse("--autonomy", "yolo")


if __name__ == "__main__":
    unittest.main()
