"""Glue between a Channel and the Orchestrator: turns your messages into tasks.

Voice: a voice note is transcribed, the transcript is echoed back ("I heard: ...") so a
mishearing is obvious, then handled exactly like typed text. With voice_replies="mirror"
(the default) a voice note gets a spoken reply plus a silent text copy; typed messages
get text. "always" and "never" force one or the other.
"""
from __future__ import annotations

import logging
from typing import Any

from alfred.core.interfaces import Channel, Inbound, Urgency
from alfred.core.orchestrator import Orchestrator
from alfred.providers.openai_compat import ProviderError
from alfred.speech import SpeechError
from alfred.speech.text import speakable

log = logging.getLogger("alfred.app")

VOICE_MODES = ("mirror", "always", "never")

GREETING = (
    "Alfred here. Ask me about your inbox (for example: \"anything urgent?\" or "
    "\"what did Sam say?\"). I only read mail for now; I can't send or change anything."
)
NO_STT = "I got your voice note, but speech-to-text isn't set up yet. Please type it for now."


async def _answer(text: str, orchestrator: Orchestrator, channel: Channel) -> str | None:
    """Run the task. On failure, tell the user (without internals) and return None."""
    try:
        return await orchestrator.run_task(text)
    except ProviderError:
        log.exception("model unreachable")
        await channel.send_text("I couldn't reach my language model. Is Ollama running?")
    except Exception:
        log.exception("task failed")
        await channel.send_text("Sorry, something went wrong with that request. Details are in the Alfred log.")
    return None


async def _try_speak(answer: str, tts: Any, channel: Channel) -> bool:
    try:
        audio, mime = await tts.synthesize(speakable(answer))
        await channel.send_voice(audio, mime)
        return True
    except Exception as exc:
        log.warning("spoken reply failed, sending text instead: %s", exc)
        return False


async def handle_inbound(
    inbound: Inbound,
    orchestrator: Orchestrator,
    channel: Channel,
    stt: Any = None,
    tts: Any = None,
    voice_replies: str = "mirror",
) -> None:
    text = (inbound.text or "").strip()
    spoke = False

    if inbound.audio and not text:
        if stt is None:
            await channel.send_text(NO_STT)
            return
        try:
            text = (await stt.transcribe(inbound.audio, inbound.audio_mime or "audio/ogg")).strip()
        except SpeechError as exc:
            await channel.send_text(f"I couldn't transcribe that voice note: {exc}")
            return
        except Exception:
            log.exception("transcription failed")
            await channel.send_text("Something went wrong while transcribing that voice note.")
            return
        if not text:
            await channel.send_text("I couldn't make out any words in that voice note.")
            return
        spoke = True
        await channel.send_text(f'I heard: "{text[:300]}"', Urgency.LOW)

    if not text:
        return
    if text.lower() in ("/start", "/help"):
        await channel.send_text(GREETING)
        return

    answer = await _answer(text, orchestrator, channel)
    if answer is None:
        return
    answer = answer or "(I have nothing to report.)"

    wants_voice = tts is not None and (voice_replies == "always" or (voice_replies == "mirror" and spoke))
    if wants_voice and await _try_speak(answer, tts, channel):
        await channel.send_text(answer, Urgency.LOW)     # silent text copy next to the audio
    else:
        await channel.send_text(answer)


async def serve_chat(
    channel: Channel,
    orchestrator: Orchestrator,
    stt: Any = None,
    tts: Any = None,
    voice_replies: str = "mirror",
) -> None:
    """Handle your messages one at a time until the channel closes."""
    async for inbound in channel.incoming():
        await handle_inbound(inbound, orchestrator, channel, stt, tts, voice_replies)
