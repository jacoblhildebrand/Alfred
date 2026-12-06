"""Chat glue tests: your messages become tasks, replies go back out."""
import unittest

from alfred.app import GREETING, REPLY_GREETING, handle_inbound, serve_chat
from alfred.core.audit import InMemoryAuditLog
from alfred.core.interfaces import Inbound, Urgency
from alfred.core.orchestrator import Orchestrator, OrchestratorConfig
from alfred.core.policy import DefaultPolicyEngine
from alfred.core.registry import Registry
from alfred.providers.openai_compat import ProviderError
from alfred.speech import SpeechError
from alfred.testing import FakeChannel, FakeProvider, FakeSTT, FakeTool, FakeTTS, say, use


def setup(script, tools=()):
    registry = Registry()
    for t in tools:
        registry.register(t)
    provider = FakeProvider(script)
    channel = FakeChannel()
    orch = Orchestrator(provider, channel, registry, DefaultPolicyEngine(), InMemoryAuditLog(), OrchestratorConfig())
    return orch, provider, channel


def sent(channel):
    return [t for t, _ in channel.texts]


class Handling(unittest.IsolatedAsyncioTestCase):
    async def test_text_becomes_a_task_and_the_answer_is_sent_back(self):
        orch, provider, channel = setup([say("Nothing urgent.")])
        await handle_inbound(Inbound(text="anything urgent?"), orch, channel)
        self.assertEqual(sent(channel), ["Nothing urgent."])
        self.assertEqual(provider.seen[0][1].content, "anything urgent?")

    async def test_tools_can_be_used_from_chat(self):
        cal = FakeTool("calendar.read")
        orch, _, channel = setup([use("calendar.read"), say("Done.")], [cal])
        await handle_inbound(Inbound(text="check my calendar"), orch, channel)
        self.assertEqual((len(cal.calls), sent(channel)), (1, ["Done."]))

    async def test_voice_notes_get_a_friendly_not_yet(self):
        orch, provider, channel = setup([])
        await handle_inbound(Inbound(audio=b"x", audio_mime="audio/ogg"), orch, channel)
        self.assertIn("speech-to-text", sent(channel)[0])
        self.assertEqual(provider.seen, [])

    async def test_empty_messages_are_ignored(self):
        orch, provider, channel = setup([])
        for inbound in (Inbound(text="   "), Inbound(text=None), Inbound()):
            await handle_inbound(inbound, orch, channel)
        self.assertEqual((sent(channel), provider.seen), ([], []))

    async def test_start_and_help_show_the_greeting_without_the_model(self):
        orch, provider, channel = setup([])
        for command in ("/start", "/HELP"):
            await handle_inbound(Inbound(text=command), orch, channel)
        self.assertEqual(sent(channel), [GREETING, GREETING])
        self.assertEqual(provider.seen, [])

    async def test_help_mentions_replying_only_when_it_is_enabled(self):
        orch, _, channel = setup([], [FakeTool("email.read")])
        await handle_inbound(Inbound(text="/help"), orch, channel)
        orch, _, channel2 = setup([], [FakeTool("email.read"), FakeTool("email.reply")])
        await handle_inbound(Inbound(text="/help"), orch, channel2)
        self.assertEqual((sent(channel), sent(channel2)), ([GREETING], [REPLY_GREETING]))

    async def test_model_down_gets_a_specific_message(self):
        class Down(FakeProvider):
            async def generate(self, *a, **k):
                raise ProviderError("connection refused")
        orch, _, channel = setup([])
        orch.provider = Down([])
        await handle_inbound(Inbound(text="hi"), orch, channel)
        self.assertIn("Ollama", sent(channel)[0])

    async def test_unexpected_errors_are_reported_without_leaking_details(self):
        class Broken(FakeProvider):
            async def generate(self, *a, **k):
                raise RuntimeError("secret internal detail: password=hunter2")
        orch, _, channel = setup([])
        orch.provider = Broken([])
        await handle_inbound(Inbound(text="hi"), orch, channel)
        self.assertIn("something went wrong", sent(channel)[0])
        self.assertNotIn("hunter2", sent(channel)[0])

    async def test_serve_chat_processes_messages_in_order_until_the_channel_closes(self):
        orch, _, channel = setup([say("one"), say("two")])

        async def incoming():
            yield Inbound(text="first")
            yield Inbound(text="second")
        channel.incoming = incoming
        await serve_chat(channel, orch)
        self.assertEqual(sent(channel), ["one", "two"])


VOICE = Inbound(audio=b"OGG", audio_mime="audio/ogg")


class VoiceFlow(unittest.IsolatedAsyncioTestCase):
    async def test_voice_note_is_transcribed_echoed_answered_and_spoken(self):
        orch, provider, channel = setup([say("You have two emails.")])
        stt, tts = FakeSTT("anything urgent?"), FakeTTS()
        await handle_inbound(VOICE, orch, channel, stt, tts)
        self.assertEqual(stt.calls, [(b"OGG", "audio/ogg")])
        self.assertEqual(provider.seen[0][1].content, "anything urgent?")
        self.assertEqual(channel.texts, [('I heard: "anything urgent?"', Urgency.LOW),
                                         ("You have two emails.", Urgency.LOW)])     # text copy is silent
        self.assertEqual(channel.voices, [(b"AUDIO", "audio/ogg")])
        self.assertEqual(tts.spoken, ["You have two emails."])

    async def test_typed_messages_get_text_only_in_mirror_mode(self):
        orch, _, channel = setup([say("Fine.")])
        tts = FakeTTS()
        await handle_inbound(Inbound(text="how are you"), orch, channel, FakeSTT(), tts)
        self.assertEqual(channel.texts, [("Fine.", Urgency.NORMAL)])
        self.assertEqual((channel.voices, tts.spoken), ([], []))

    async def test_always_mode_speaks_typed_messages_too(self):
        orch, _, channel = setup([say("Fine.")])
        await handle_inbound(Inbound(text="hi"), orch, channel, None, FakeTTS(), "always")
        self.assertEqual(len(channel.voices), 1)
        self.assertEqual(channel.texts, [("Fine.", Urgency.LOW)])

    async def test_never_mode_answers_voice_notes_in_text(self):
        orch, _, channel = setup([say("Fine.")])
        tts = FakeTTS()
        await handle_inbound(VOICE, orch, channel, FakeSTT("hi"), tts, "never")
        self.assertEqual(channel.texts[-1], ("Fine.", Urgency.NORMAL))
        self.assertEqual((channel.voices, tts.spoken), ([], []))

    async def test_voice_note_without_tts_is_answered_in_text(self):
        orch, _, channel = setup([say("Fine.")])
        await handle_inbound(VOICE, orch, channel, FakeSTT("hi"), None)
        self.assertEqual(channel.texts[-1], ("Fine.", Urgency.NORMAL))

    async def test_transcription_problems_are_explained_and_nothing_runs(self):
        cases = [
            (FakeSTT(error=SpeechError("that voice note is too long (600s)")), "too long"),
            (FakeSTT(error=RuntimeError("secret internal detail")), "went wrong"),
            (FakeSTT(text="   "), "couldn't make out"),
        ]
        for stt, expected in cases:
            with self.subTest(expected=expected):
                orch, provider, channel = setup([])
                await handle_inbound(VOICE, orch, channel, stt, FakeTTS())
                self.assertEqual(len(channel.texts), 1)
                self.assertIn(expected, channel.texts[0][0])
                self.assertNotIn("secret", channel.texts[0][0])
                self.assertEqual(provider.seen, [])

    async def test_a_failing_voice_engine_falls_back_to_text(self):
        orch, _, channel = setup([say("Fine.")])
        await handle_inbound(VOICE, orch, channel, FakeSTT("hi"), FakeTTS(error=SpeechError("no audio")))
        self.assertEqual(channel.voices, [])
        self.assertEqual(channel.texts[-1], ("Fine.", Urgency.NORMAL))       # normal, audible notification

    async def test_a_failing_voice_upload_falls_back_to_text(self):
        class NoVoice(FakeChannel):
            async def send_voice(self, audio, mime):
                raise RuntimeError("upload failed")
        orch, provider, _ = setup([say("Fine.")])
        channel = NoVoice()
        await handle_inbound(VOICE, orch, channel, FakeSTT("hi"), FakeTTS())
        self.assertEqual(channel.texts[-1], ("Fine.", Urgency.NORMAL))

    async def test_spoken_text_has_markdown_and_links_removed(self):
        orch, _, channel = setup([say("**Bold** see https://x.com/a")])
        tts = FakeTTS()
        await handle_inbound(VOICE, orch, channel, FakeSTT("hi"), tts)
        self.assertEqual(tts.spoken, ["Bold see a link"])
        self.assertIn("**Bold**", channel.texts[-1][0])                     # the text copy is untouched

    async def test_serve_chat_passes_the_speech_engines_along(self):
        orch, _, channel = setup([say("one")])

        async def incoming():
            yield VOICE
        channel.incoming = incoming
        await serve_chat(channel, orch, FakeSTT("hello"), FakeTTS())
        self.assertEqual(len(channel.voices), 1)


if __name__ == "__main__":
    unittest.main()
