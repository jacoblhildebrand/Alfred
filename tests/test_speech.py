"""Speech tests. Whisper and Piper are replaced by fakes; ffmpeg encoding is tested for real when available."""
import asyncio
import importlib.util
import io
import math
import os
import struct
import subprocess
import tempfile
import unittest
import wave
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

from alfred.core.threads import run_blocking
from alfred.speech import SpeechError
from alfred.speech.encode import OpusEncodingTTS, decode_to_float32_16k, ffmpeg_path, wav_to_ogg_opus
from alfred.speech.stt_whisper import WhisperSTT, _default_decoder
from alfred.speech.text import speakable
from alfred.speech.tts_piper import PiperTTS


def sine_wav(seconds=1.0, rate=22050):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / rate)))
                               for i in range(int(rate * seconds))))
    return buf.getvalue()


def has_libopus():
    exe = ffmpeg_path()
    if not exe:
        return False
    try:
        out = subprocess.run([exe, "-hide_banner", "-encoders"], capture_output=True, timeout=20).stdout
    except Exception:
        return False
    return b"libopus" in out


class Speakable(unittest.TestCase):
    def test_markdown_links_and_bullets_become_plain_speech(self):
        text = "**Two** urgent emails:\n- Sam: see https://x.com/a?b=1 now\n- [Bank](https://b.com) alert"
        self.assertEqual(speakable(text), "Two urgent emails: Sam: see a link now. Bank alert")

    def test_numbered_lists_and_extra_whitespace(self):
        self.assertEqual(speakable("1. one\n2) two\n\n\n  three   "), "one. two. three")

    def test_empty_input(self):
        self.assertEqual((speakable(""), speakable(None)), ("", ""))

    def test_short_text_is_untouched(self):
        self.assertEqual(speakable("You have no urgent email."), "You have no urgent email.")

    def test_long_text_is_cut_at_a_sentence_and_points_to_the_text(self):
        text = " ".join(f"This is sentence number {i}." for i in range(100))
        out = speakable(text, max_chars=200)
        self.assertTrue(out.endswith("The rest is in the text message."))
        body = out[: -len(" The rest is in the text message.")]
        self.assertTrue(body.endswith("."))
        self.assertLessEqual(len(body), 200)

    def test_long_text_without_sentences_is_cut_at_a_word(self):
        out = speakable("word " * 500, max_chars=100)
        self.assertNotIn("wor ", out)
        self.assertLessEqual(len(out), 100 + 40)


def make_stt(*args, **kw):
    kw.setdefault("decoder", lambda audio: None)       # exercise the BytesIO path unless a test says otherwise
    return WhisperSTT(*args, **kw)


class FakeWhisper:
    def __init__(self, texts=("  hello   there ", "Alfred"), duration=3.0):
        self.texts, self.duration = texts, duration
        self.calls = []
        self.consumed = False

    def transcribe(self, audio, **kwargs):
        self.calls.append((audio.read() if hasattr(audio, "read") else audio, kwargs))

        def segments():
            self.consumed = True
            for t in self.texts:
                yield SimpleNamespace(text=t)
        return segments(), SimpleNamespace(duration=self.duration)


class Whisper(unittest.IsolatedAsyncioTestCase):
    async def test_transcribes_bytes_with_vad_and_joins_segments(self):
        model = FakeWhisper()
        stt = make_stt(language="en", model_factory=lambda *a: model)
        self.assertEqual(await stt.transcribe(b"OGGBYTES", "audio/ogg"), "hello there Alfred")
        audio, kwargs = model.calls[0]
        self.assertEqual(audio, b"OGGBYTES")
        self.assertEqual((kwargs["language"], kwargs["vad_filter"]), ("en", True))

    async def test_model_is_loaded_once_and_lazily(self):
        loads = []
        stt = make_stt("base", device="cuda", compute_type="float16",
                         model_factory=lambda *a: loads.append(a) or FakeWhisper())
        self.assertEqual(loads, [])
        await stt.transcribe(b"a")
        await stt.transcribe(b"b")
        self.assertEqual(loads, [("base", "cuda", "float16")])

    async def test_cpu_defaults_to_int8(self):
        loads = []
        await make_stt("small", device="cpu", model_factory=lambda *a: loads.append(a) or FakeWhisper()).warmup()
        self.assertEqual(loads, [("small", "cpu", "int8")])

    async def test_silence_gives_empty_text(self):
        stt = make_stt(model_factory=lambda *a: FakeWhisper(texts=()))
        self.assertEqual(await stt.transcribe(b"x"), "")

    async def test_too_long_voice_notes_are_refused_before_transcribing(self):
        model = FakeWhisper(duration=600)
        stt = make_stt(max_seconds=120, model_factory=lambda *a: model)
        with self.assertRaises(SpeechError) as cm:
            await stt.transcribe(b"x")
        self.assertIn("too long", str(cm.exception))
        self.assertFalse(model.consumed)                    # no time wasted on it

    async def test_decode_failures_become_speech_errors_without_internals(self):
        class Broken:
            def transcribe(self, *a, **k):
                raise RuntimeError("C:\\secret\\path\\decoder.dll exploded")
        with self.assertLogs("alfred.speech", level="WARNING") as logs:
            with self.assertRaises(SpeechError) as cm:
                await make_stt(model_factory=lambda *a: Broken()).transcribe(b"x")
        self.assertNotIn("secret", str(cm.exception))                 # what the user sees
        self.assertIn("decoder.dll exploded", logs.output[0])         # what the developer sees
        self.assertIn("Traceback", logs.output[0])

    @unittest.skipIf(importlib.util.find_spec("faster_whisper"), "faster-whisper is installed")
    async def test_missing_library_gives_an_install_hint(self):
        with self.assertRaises(SpeechError) as cm:
            await make_stt().warmup()
        self.assertIn("pip install faster-whisper", str(cm.exception))


class WhisperDecoding(unittest.IsolatedAsyncioTestCase):
    async def test_decoded_samples_are_handed_to_whisper_instead_of_raw_bytes(self):
        model = FakeWhisper()
        stt = make_stt(model_factory=lambda *a: model, decoder=lambda audio: "SAMPLES")
        await stt.transcribe(b"ogg bytes")
        self.assertEqual(model.calls[0][0], "SAMPLES")

    async def test_decoder_returning_none_falls_back_to_bytes(self):
        model = FakeWhisper()
        await make_stt(model_factory=lambda *a: model, decoder=lambda audio: None).transcribe(b"raw")
        self.assertEqual(model.calls[0][0], b"raw")

    async def test_audio_with_no_samples_means_no_speech_without_calling_whisper(self):
        import numpy as np
        model = FakeWhisper()
        stt = make_stt(model_factory=lambda *a: model, decoder=lambda audio: np.zeros(0, dtype=np.float32))
        self.assertEqual(await stt.transcribe(b"x"), "")
        self.assertEqual(model.calls, [])

    async def test_undecodable_audio_is_a_clean_error(self):
        def refuse(audio):
            raise SpeechError("that audio couldn't be decoded")
        with self.assertRaises(SpeechError) as cm:
            await make_stt(model_factory=lambda *a: FakeWhisper(), decoder=refuse).transcribe(b"junk")
        self.assertIn("couldn't be decoded", str(cm.exception))

    def test_default_decoder_steps_aside_when_ffmpeg_is_missing(self):
        with mock.patch.dict(os.environ, {"ALFRED_FFMPEG": os.path.join("no", "such", "ffmpeg")}):
            self.assertIsNone(_default_decoder(b"anything"))


@unittest.skipUnless(ffmpeg_path(), "ffmpeg is not available")
class RealDecoding(unittest.TestCase):
    def test_wav_is_decoded_to_16khz_float_samples(self):
        import numpy as np
        raw = decode_to_float32_16k(sine_wav(1.0, rate=22050))
        samples = np.frombuffer(raw, dtype=np.float32)
        self.assertAlmostEqual(len(samples), 16000, delta=200)      # 1 second at 16 kHz, resampled
        self.assertGreater(float(np.abs(samples).max()), 0.1)       # the tone survived
        self.assertLessEqual(float(np.abs(samples).max()), 1.0)

    @unittest.skipUnless(has_libopus(), "ffmpeg without libopus")
    def test_a_telegram_style_ogg_opus_voice_note_is_decoded(self):
        import numpy as np
        ogg = wav_to_ogg_opus(sine_wav(1.0))
        samples = np.frombuffer(decode_to_float32_16k(ogg), dtype=np.float32)
        self.assertAlmostEqual(len(samples), 16000, delta=800)
        self.assertGreater(float(np.abs(samples).max()), 0.05)

    def test_default_decoder_returns_a_float32_array(self):
        import numpy as np
        out = _default_decoder(sine_wav(0.5))
        self.assertEqual(out.dtype, np.float32)

    def test_garbage_is_a_clean_error(self):
        with self.assertLogs("alfred.speech", level="WARNING"):
            with self.assertRaises(SpeechError) as cm:
                decode_to_float32_16k(b"this is definitely not audio")
        self.assertIn("couldn't be decoded", str(cm.exception))


class NewApiVoice:
    """Piper 1.3+ shape: synthesize_wav(text, wav_file)."""
    def synthesize_wav(self, text, wav):
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(22050)
        wav.writeframes(b"\x01\x00" * 2205)


class OldApiVoice:
    """Piper 1.2 shape: synthesize(text, wav_file)."""
    def synthesize(self, text, wav):
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(22050)
        wav.writeframes(b"\x01\x00" * 2205)


class SilentVoice:
    def synthesize_wav(self, text, wav):
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(22050)


class Piper(unittest.IsolatedAsyncioTestCase):
    async def test_both_api_shapes_produce_valid_wav(self):
        for voice in (NewApiVoice(), OldApiVoice()):
            with self.subTest(api=type(voice).__name__):
                audio, mime = await PiperTTS("v.onnx", voice_loader=lambda p, v=voice: v).synthesize("hello")
                self.assertEqual(mime, "audio/wav")
                with wave.open(io.BytesIO(audio)) as w:
                    self.assertEqual((w.getnchannels(), w.getframerate(), w.getnframes()), (1, 22050, 2205))

    async def test_voice_is_loaded_once(self):
        loads = []
        tts = PiperTTS("v.onnx", voice_loader=lambda p: loads.append(p) or NewApiVoice())
        await tts.warmup()
        await tts.synthesize("a")
        await tts.synthesize("b")
        self.assertEqual(loads, ["v.onnx"])

    async def test_no_audio_is_an_error(self):
        with self.assertRaises(SpeechError):
            await PiperTTS("v.onnx", voice_loader=lambda p: SilentVoice()).synthesize("hi")

    async def test_engine_failures_become_speech_errors_without_internals(self):
        class Broken:
            def synthesize_wav(self, text, wav):
                raise RuntimeError("model at C:\\secret\\voice.onnx is corrupt")
        with self.assertLogs("alfred.speech", level="WARNING") as logs:
            with self.assertRaises(SpeechError) as cm:
                await PiperTTS("v.onnx", voice_loader=lambda p: Broken()).synthesize("hi")
        self.assertNotIn("secret", str(cm.exception))
        self.assertIn("voice.onnx is corrupt", logs.output[0])

    async def test_missing_voice_file_is_reported_by_name(self):
        with self.assertRaises(SpeechError) as cm:
            await PiperTTS(os.path.join("no", "such", "voice.onnx")).warmup()
        self.assertIn("not found", str(cm.exception))

    @unittest.skipIf(importlib.util.find_spec("piper"), "piper is installed")
    async def test_missing_library_gives_an_install_hint(self):
        with voice_files() as path:
            with self.assertRaises(SpeechError) as cm:
                await PiperTTS(path).warmup()
        self.assertIn("pip install piper-tts", str(cm.exception))

    async def test_missing_config_file_explains_the_naming(self):
        with voice_files(with_config=False) as path:
            with self.assertRaises(SpeechError) as cm:
                await PiperTTS(path).warmup()
        self.assertIn("v.onnx.json", str(cm.exception))
        self.assertIn("same plus .json", str(cm.exception))


@contextmanager
def voice_files(with_config=True):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "v.onnx")
        open(path, "wb").close()
        if with_config:
            open(path + ".json", "w").close()
        yield path


@unittest.skipUnless(has_libopus(), "ffmpeg with libopus is not available")
class RealEncoding(unittest.TestCase):
    def test_wav_becomes_a_telegram_compatible_ogg_opus_file(self):
        wav = sine_wav(1.0)
        ogg = wav_to_ogg_opus(wav)
        self.assertTrue(ogg.startswith(b"OggS"))
        self.assertIn(b"OpusHead", ogg[:200])
        self.assertLess(len(ogg), len(wav) // 5)           # speech-grade bitrate: far smaller than WAV

    def test_garbage_input_is_a_clean_error(self):
        with self.assertRaises(SpeechError):
            wav_to_ogg_opus(b"this is not audio")


class FfmpegMissing(unittest.TestCase):
    def test_missing_ffmpeg_gives_an_install_hint(self):
        with mock.patch.dict(os.environ, {"ALFRED_FFMPEG": os.path.join("no", "such", "ffmpeg")}):
            with self.assertRaises(SpeechError) as cm:
                wav_to_ogg_opus(sine_wav(0.1))
        self.assertIn("winget install", str(cm.exception))


class FakeInner:
    def __init__(self, mime="audio/wav"):
        self.mime = mime
        self.calls = 0

    async def synthesize(self, text):
        self.calls += 1
        return b"RIFFwav", self.mime


class Opus(unittest.IsolatedAsyncioTestCase):
    async def test_wav_is_encoded_to_ogg(self):
        tts = OpusEncodingTTS(FakeInner(), encoder=lambda wav: b"OggS" + wav)
        self.assertEqual(await tts.synthesize("hi"), (b"OggSRIFFwav", "audio/ogg"))

    async def test_non_wav_audio_passes_through_untouched(self):
        def never(_):
            raise AssertionError("must not encode")
        tts = OpusEncodingTTS(FakeInner("audio/mpeg"), encoder=never)
        self.assertEqual(await tts.synthesize("hi"), (b"RIFFwav", "audio/mpeg"))

    async def test_encoding_failure_falls_back_to_wav_and_warns_once(self):
        def fail(_):
            raise SpeechError("ffmpeg wasn't found")
        tts = OpusEncodingTTS(FakeInner(), encoder=fail)
        with self.assertLogs("alfred.speech", level="WARNING") as logs:
            self.assertEqual(await tts.synthesize("a"), (b"RIFFwav", "audio/wav"))
            self.assertEqual(await tts.synthesize("b"), (b"RIFFwav", "audio/wav"))
        self.assertEqual(len(logs.records), 1)

    async def test_warmup_warns_when_ffmpeg_is_missing(self):
        with mock.patch.dict(os.environ, {"ALFRED_FFMPEG": os.path.join("no", "such", "ffmpeg")}):
            with self.assertLogs("alfred.speech", level="WARNING") as logs:
                await OpusEncodingTTS(FakeInner()).warmup()
        self.assertIn("winget install", logs.output[0])


class RunBlocking(unittest.IsolatedAsyncioTestCase):
    async def test_returns_results_and_forwards_exceptions(self):
        self.assertEqual(await run_blocking(lambda a, b: a + b, 2, 3), 5)
        with self.assertRaises(ValueError):
            await run_blocking(lambda: (_ for _ in ()).throw(ValueError("x")))

    async def test_cancelling_the_waiter_does_not_wait_for_the_thread(self):
        import time
        task = asyncio.create_task(run_blocking(time.sleep, 2))
        await asyncio.sleep(0.05)
        task.cancel()
        started = asyncio.get_running_loop().time()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertLess(asyncio.get_running_loop().time() - started, 0.5)


if __name__ == "__main__":
    unittest.main()
