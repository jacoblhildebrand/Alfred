"""Glue between a Channel and the Orchestrator: turns your messages into tasks.

Voice: a voice note is transcribed, the transcript is echoed back ("I heard: ...") so a
mishearing is obvious, then handled exactly like typed text. With voice_replies="mirror"
(the default) a voice note gets a spoken reply plus a silent text copy; typed messages
get text. "always" and "never" force one or the other.

Memory: a short Conversation is kept so follow-ups work ("make it friendlier"). /new clears it.
"""
from __future__ import annotations

import logging
from typing import Any

from alfred.core.conversation import Conversation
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
REPLY_GREETING = (
    "Alfred here. Ask me about your inbox (\"anything urgent?\", \"what did Sam say?\"). "
    "I can also reply to emails: say \"reply to Sam: yes, Thursday works\" and I'll show you the "
    "exact message to approve before anything is sent. /new starts a fresh conversation."
)
NO_STT = "I got your voice note, but speech-to-text isn't set up yet. Please type it for now."


async def _answer(
    text: str, orchestrator: Orchestrator, channel: Channel, conversation: Conversation | None = None
) -> str | None:
    """Run the task. On failure, tell the user (without internals) and return None."""
    try:
        if conversation is None:
            return await orchestrator.run_task(text)
        answer = await orchestrator.run_task(
            text, history=conversation.history(), tainted=conversation.tainted
        )
        conversation.record(orchestrator.last_turn, orchestrator.last_tainted)
        return answer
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
    conversation: Conversation | None = None,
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
        can_reply = any(spec.name == "email.reply" for spec in orchestrator.registry.specs())
        await channel.send_text(REPLY_GREETING if can_reply else GREETING)
        return
    if text.lower() in ("/new", "/reset"):
        if conversation is not None:
            conversation.reset()
        await channel.send_text("Okay, starting a fresh conversation.")
        return

    answer = await _answer(text, orchestrator, channel, conversation)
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
    conversation: Conversation | None = None,
) -> None:
    """Handle your messages one at a time until the channel closes."""
    conversation = conversation if conversation is not None else Conversation()
    async for inbound in channel.incoming():
        await handle_inbound(inbound, orchestrator, channel, stt, tts, voice_replies, conversation)
