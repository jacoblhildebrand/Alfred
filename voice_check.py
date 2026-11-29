"""
Try Alfred's voice on its own: no Telegram, no language model.

Install first:   py -m pip install -r requirements-voice.txt
(and ffmpeg for voice-bubble audio: winget install Gyan.FFmpeg)

    py voice_check.py --tts-model C:\\voices\\en_US-lessac-medium.onnx --say "Hello from Alfred"
        speaks the sentence and writes alfred_voice.ogg (or .wav); open it to listen

    py voice_check.py --stt-model small --transcribe my_recording.ogg
        prints what Whisper heard in an audio file (ogg, wav, mp3, m4a...)

    py voice_check.py --stt-model small --tts-model C:\\voices\\en_US-lessac-medium.onnx --roundtrip "Do I have any urgent email?"
        speaks a sentence, then transcribes it again, with timings: a full self-test
        of both engines, and a good way to see whether your machine is fast enough

Options: --stt-device cpu|cuda|auto (use cpu if your GPU memory is full), --stt-language en
"""
import argparse
import asyncio
import difflib
import logging
import re
import time

from alfred.speech import SpeechError
from alfred.speech.encode import OpusEncodingTTS
from alfred.speech.stt_whisper import WhisperSTT
from alfred.speech.tts_piper import PiperTTS


def timed(label: str, started: float) -> None:
    print(f"  {label}: {time.perf_counter() - started:.1f}s")


def words(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()


async def run(args: argparse.Namespace) -> None:
    stt = WhisperSTT(args.stt_model, device=args.stt_device, language=args.stt_language) if args.stt_model else None
    piper = PiperTTS(args.tts_model) if args.tts_model else None

    if args.say:
        if not piper:
            raise SystemExit("--say needs --tts-model")
        tts = OpusEncodingTTS(piper)
        t = time.perf_counter()
        await tts.warmup()
        timed("loading voice", t)
        t = time.perf_counter()
        audio, mime = await tts.synthesize(args.say)
        timed("speaking", t)
        path = "alfred_voice." + ("ogg" if mime == "audio/ogg" else "wav")
        with open(path, "wb") as f:
            f.write(audio)
        print(f"Wrote {path} ({len(audio):,} bytes, {mime}). Open it to listen.")
        if mime != "audio/ogg":
            print("Note: ffmpeg wasn't found, so this is a plain WAV. Telegram will show it as a file, "
                  "not a voice bubble. Install ffmpeg to fix that.")

    if args.transcribe:
        if not stt:
            raise SystemExit("--transcribe needs --stt-model")
        with open(args.transcribe, "rb") as f:
            audio = f.read()
        t = time.perf_counter()
        await stt.warmup()
        timed("loading speech model", t)
        t = time.perf_counter()
        text = await stt.transcribe(audio)
        timed("transcribing", t)
        print(f'Heard: "{text}"')

    if args.roundtrip:
        if not (stt and piper):
            raise SystemExit("--roundtrip needs both --stt-model and --tts-model")
        await asyncio.gather(piper.warmup(), stt.warmup())
        t = time.perf_counter()
        wav, _ = await piper.synthesize(args.roundtrip)
        timed("speaking", t)
        t = time.perf_counter()
        heard = await stt.transcribe(wav, "audio/wav")
        timed("transcribing", t)
        match = difflib.SequenceMatcher(None, words(args.roundtrip), words(heard)).ratio()
        print(f'Said:  "{args.roundtrip}"\nHeard: "{heard}"\nMatch: {match:.0%}')


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--stt-model")
    ap.add_argument("--stt-device", default="auto", choices=["auto", "cpu", "cuda"])
    ap.add_argument("--stt-language", default=None)
    ap.add_argument("--tts-model")
    ap.add_argument("--say")
    ap.add_argument("--transcribe")
    ap.add_argument("--roundtrip")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if not (args.say or args.transcribe or args.roundtrip):
        ap.error("choose one of --say, --transcribe or --roundtrip")
    try:
        asyncio.run(run(args))
    except SpeechError as exc:
        raise SystemExit(f"Speech problem: {exc}")
    except FileNotFoundError as exc:
        raise SystemExit(f"File not found: {exc.filename}")


if __name__ == "__main__":
    main()
