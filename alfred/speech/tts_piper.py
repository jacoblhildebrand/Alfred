"""
Text-to-speech with Piper (runs locally, fast on CPU).

    pip install piper-tts

You also need a voice: a .onnx file plus its .onnx.json next to it. See Piper's
README for downloading one (recent versions: py -m piper.download_voices en_US-lessac-medium).

Piper's Python API has changed between releases, so this adapter supports both
shapes: newer versions expose synthesize_wav(text, wav_file); older ones take
synthesize(text, wav_file). Output is WAV; see encode.py for Telegram voice notes.
"""
from __future__ import annotations

import io
import logging
import os
import threading
import wave
from typing import Any, Callable

from alfred.core.threads import run_blocking
from alfred.speech import SpeechError

log = logging.getLogger("alfred.speech")


def _load_piper_voice(model_path: str) -> Any:
    if not os.path.exists(model_path):
        raise SpeechError(f"Piper voice file not found: {model_path}")
    config_path = model_path + ".json"
    if not os.path.exists(config_path):
        raise SpeechError(
            f"Piper voice config not found: {config_path}. It must sit next to the .onnx file and be "
            "named the same plus .json (for example en_US-lessac-medium.onnx.json)."
        )
    try:
        from piper import PiperVoice
    except ImportError:
        raise SpeechError("Piper isn't installed. Run: py -m pip install piper-tts") from None
    return PiperVoice.load(model_path)


class PiperTTS:
    def __init__(self, model_path: str, voice_loader: Callable[[str], Any] | None = None) -> None:
        self._path = model_path
        self._loader = voice_loader or _load_piper_voice
        self._voice: Any = None
        self._lock = threading.Lock()      # one synthesis at a time; the voice object isn't thread-safe

    def _get_voice(self) -> Any:
        if self._voice is None:
            self._voice = self._loader(self._path)
        return self._voice

    async def warmup(self) -> None:
        def load() -> None:
            with self._lock:
                self._get_voice()
        await run_blocking(load)

    def _synthesize(self, text: str) -> bytes:
        with self._lock:
            voice = self._get_voice()
            buffer = io.BytesIO()
            with wave.open(buffer, "wb") as wav:
                if hasattr(voice, "synthesize_wav"):
                    voice.synthesize_wav(text, wav)
                else:
                    voice.synthesize(text, wav)
            data = buffer.getvalue()
        if len(data) <= 44:                # a WAV header and no samples
            raise SpeechError("Piper produced no audio")
        return data

    async def synthesize(self, text: str) -> tuple[bytes, str]:
        try:
            return await run_blocking(self._synthesize, text), "audio/wav"
        except SpeechError:
            raise
        except Exception as exc:
            log.warning("speech synthesis failed: %s: %s", type(exc).__name__, exc, exc_info=True)
            raise SpeechError(f"speech synthesis failed ({type(exc).__name__})") from None
