"""Make written replies pleasant to listen to."""
from __future__ import annotations

import re

_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"https?://\S+|www\.\S+")
_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+", re.MULTILINE)
_MARKUP = re.compile(r"[*_`#>~|]+")
_LINE_BREAK = re.compile(r"(?<![.!?:;,])[ \t]*\n+[ \t]*")
_SUFFIX = " The rest is in the text message."


def speakable(text: str, max_chars: int = 700) -> str:
    """Strip markdown, spell out links, join lines into sentences, and shorten long
    replies at a sentence boundary (the full text is sent alongside the audio)."""
    if not text:
        return ""
    t = _MD_LINK.sub(r"\1", text)
    t = _URL.sub("a link", t)
    t = _BULLET.sub("", t)
    t = _MARKUP.sub("", t)
    t = _LINE_BREAK.sub(". ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= max_chars:
        return t
    cut = t[:max_chars]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    cut = cut[: end + 1] if end > max_chars // 2 else cut.rsplit(" ", 1)[0]
    return cut.rstrip() + _SUFFIX
