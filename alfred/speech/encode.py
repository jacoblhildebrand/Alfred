"""
ffmpeg helpers for voice.

  * wav_to_ogg_opus: turn Piper's WAV into an OGG/Opus voice note, which is what
    Telegram needs to show a proper voice bubble.
  * decode_to_float32_16k: turn ANY audio (a Telegram voice note, mp3, m4a...) into the
    raw samples Whisper wants. Doing this with ffmpeg makes Alfred independent of
    whichever PyAV version faster-whisper happens to be installed with.

ffmpeg is a command-line tool:

    Windows:  winget install Gyan.FFmpeg      (then restart your terminal)
    Linux:    sudo apt install ffmpeg
    macOS:    brew install ffmpeg

If ffmpeg is missing, Alfred still works: the audio is sent as a WAV file instead
of a voice bubble, and a warning is logged once.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from typing import Any, Callable

from alfred.core.threads import run_blocking
from alfred.speech import SpeechError

log = logging.getLogger("alfred.speech")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)     # Windows only; 0 elsewhere
_WAV_TYPES = {"audio/wav", "audio/x-wav"}


def ffmpeg_path() -> str | None:
    override = os.environ.get("ALFRED_FFMPEG")
    if override:
        return override if os.path.exists(override) else None
    return shutil.which("ffmpeg")


def wav_to_ogg_opus(wav: bytes, timeout_s: float = 60.0) -> bytes:
    exe = ffmpeg_path()
    if not exe:
        raise SpeechError(
            "ffmpeg wasn't found, so I can't make voice-note audio. "
            "Install it (Windows: winget install Gyan.FFmpeg) and restart Alfred."
        )
    command = [
        exe, "-hide_banner", "-loglevel", "error", "-y", "-i", "pipe:0",
        "-c:a", "libopus", "-b:a", "24k", "-application", "voip", "-ar", "48000", "-ac", "1",
        "-f", "ogg", "pipe:1",
    ]
    try:
        done = subprocess.run(command, input=wav, capture_output=True, timeout=timeout_s,
                              creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SpeechError(f"ffmpeg failed to run ({type(exc).__name__})") from None
    if done.returncode != 0 or not done.stdout.startswith(b"OggS"):
        detail = done.stderr.decode(errors="replace").strip()[:200]
        raise SpeechError(f"ffmpeg couldn't convert the audio: {detail or 'unknown error'}")
    return done.stdout


def decode_to_float32_16k(audio: bytes, timeout_s: float = 60.0) -> bytes:
    """Any audio format -> raw mono 16 kHz float32 little-endian samples."""
    exe = ffmpeg_path()
    if not exe:
        raise SpeechError("ffmpeg wasn't found, so I can't decode audio.")
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "input")        # a real file, so seek-heavy formats (m4a) work too
        with open(source, "wb") as f:
            f.write(audio)
        command = [exe, "-hide_banner", "-loglevel", "error", "-i", source,
                   "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"]
        try:
            done = subprocess.run(command, capture_output=True, timeout=timeout_s, creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SpeechError(f"ffmpeg failed to run ({type(exc).__name__})") from None
    if done.returncode != 0:
        log.warning("ffmpeg could not decode audio: %s", done.stderr.decode(errors="replace").strip()[:300])
        raise SpeechError("that audio couldn't be decoded")
    return done.stdout


class OpusEncodingTTS:
    """Wraps another TTS: WAV in, OGG/Opus out. Falls back to the plain WAV if encoding fails."""

    def __init__(self, inner: Any, encoder: Callable[[bytes], bytes] | None = None) -> None:
        self._inner = inner
        self._encode = encoder or wav_to_ogg_opus
        self._warned = False

    async def warmup(self) -> None:
        if hasattr(self._inner, "warmup"):
            await self._inner.warmup()
        if self._encode is wav_to_ogg_opus and not ffmpeg_path():
            self._warn("ffmpeg wasn't found; spoken replies will be sent as WAV files, not voice bubbles. "
                       "Install it with: winget install Gyan.FFmpeg")

    def _warn(self, message: str) -> None:
        if not self._warned:
            self._warned = True
            log.warning(message)

    async def synthesize(self, text: str) -> tuple[bytes, str]:
        audio, mime = await self._inner.synthesize(text)
        if mime.split(";")[0].strip().lower() not in _WAV_TYPES:
            return audio, mime
        try:
            return await run_blocking(self._encode, audio), "audio/ogg"
        except SpeechError as exc:
            self._warn(str(exc))
            return audio, mime
