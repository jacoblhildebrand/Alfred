"""
Speech-to-text with faster-whisper (runs locally).

    pip install faster-whisper

Notes for small machines: the model is loaded lazily and kept in memory. On CPU it
defaults to int8, which is much lighter. If your GPU memory is already full with the
language model, use device="cpu" so the two don't fight over VRAM.

Audio decoding: when ffmpeg is installed (recommended: winget install Gyan.FFmpeg) Alfred
decodes voice notes with it and gives Whisper the finished samples. That avoids a known
problem where faster-whisper's own decoder (PyAV) breaks on some version combinations
("open() got an unexpected keyword argument 'metadata_errors'"). Without ffmpeg, Alfred
falls back to faster-whisper's built-in decoding.
"""
from __future__ import annotations

import io
import logging
import os
import re
import threading
from typing import Any, Callable

from alfred.core.threads import run_blocking
from alfred.speech import SpeechError
from alfred.speech.encode import decode_to_float32_16k, ffmpeg_path

log = logging.getLogger("alfred.speech")


def _load_whisper(model_size: str, device: str, compute_type: str) -> Any:
    # On Windows without Developer Mode, huggingface_hub prints a long (harmless) warning about
    # symlinks every time it downloads a model. It only affects disk usage, so keep it quiet.
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise SpeechError("faster-whisper isn't installed. Run: py -m pip install faster-whisper") from None
    return WhisperModel(model_size, device=device, compute_type=compute_type)


def _default_decoder(audio: bytes) -> Any:
    """ffmpeg -> numpy samples. Returns None to let faster-whisper decode the audio itself."""
    if not ffmpeg_path():
        return None
    try:
        import numpy as np
    except ImportError:
        return None
    return np.frombuffer(decode_to_float32_16k(audio), dtype=np.float32)


class WhisperSTT:
    def __init__(
        self,
        model_size: str = "small",
        device: str = "auto",              # "auto" | "cpu" | "cuda"
        compute_type: str = "auto",
        language: str | None = None,       # e.g. "en"; None = detect
        max_seconds: float = 180.0,        # refuse longer voice notes instead of tying up the machine
        model_factory: Callable[[str, str, str], Any] | None = None,
        decoder: Callable[[bytes], Any] = _default_decoder,
    ) -> None:
        self._size = model_size
        self._device = device
        self._compute = "int8" if (compute_type == "auto" and device == "cpu") else compute_type
        self._language = language
        self._max_seconds = max_seconds
        self._factory = model_factory or _load_whisper
        self._decoder = decoder
        self._model: Any = None
        self._lock = threading.Lock()

    def _get_model(self) -> Any:
        with self._lock:
            if self._model is None:
                self._model = self._factory(self._size, self._device, self._compute)
            return self._model

    async def warmup(self) -> None:
        await run_blocking(self._get_model)

    def _transcribe(self, audio: bytes) -> str:
        model = self._get_model()
        source = self._decoder(audio)
        if source is None:
            source = io.BytesIO(audio)           # no ffmpeg: faster-whisper decodes it itself
        elif getattr(source, "size", 1) == 0:
            return ""                            # decoded fine, but there was no audio in it
        segments, info = model.transcribe(
            source, language=self._language, vad_filter=True, beam_size=1
        )
        duration = getattr(info, "duration", None)
        if duration and duration > self._max_seconds:
            raise SpeechError(f"that voice note is too long ({duration:.0f}s; my limit is {self._max_seconds:.0f}s)")
        text = " ".join(segment.text.strip() for segment in segments)
        return re.sub(r"\s+", " ", text).strip()

    async def transcribe(self, audio: bytes, mime: str = "audio/ogg") -> str:
        try:
            return await run_blocking(self._transcribe, audio)
        except SpeechError:
            raise
        except Exception as exc:
            # The user-facing message stays generic (no paths or internals in chat),
            # but the real cause, with traceback, goes to the log for debugging.
            log.warning("transcription failed: %s: %s", type(exc).__name__, exc, exc_info=True)
            raise SpeechError(f"I couldn't decode that audio ({type(exc).__name__})") from None
