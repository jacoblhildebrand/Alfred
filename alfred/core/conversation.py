"""
Short-term chat memory, so a follow-up like "make it shorter" can refer to the draft
Alfred just showed you.

Safety rules:
  * Content that came from outside (emails, web pages) is NEVER kept; it is replaced by a
    placeholder. A malicious email therefore can't sit in memory and steer later messages.
  * But the conversation stays TAINTED once outside content was involved: until it expires
    or you send /new, every state-changing action still needs your approval, whatever the
    autonomy setting. Otherwise a follow-up ("send it") could skip the check the first
    message would have triggered.
  * Memory is dropped after a period of silence (default 30 minutes).
"""
from __future__ import annotations

import time
from typing import Callable

from alfred.core.interfaces import Message

OMITTED = "[content from an email or web page; not kept in conversation memory]"


def _keep(message: Message) -> Message:
    content = OMITTED if message.content.startswith("<untrusted") else message.content
    return Message(message.role, content, list(message.tool_calls), message.tool_call_id)


class Conversation:
    def __init__(
        self,
        ttl_s: float = 1800.0,
        max_messages: int = 24,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_s
        self._max = max_messages
        self._clock = clock
        self._turns: list[list[Message]] = []      # whole turns only, so tool calls never lose their results
        self._tainted = False
        self._last: float | None = None

    def _expire(self) -> None:
        if self._last is not None and self._clock() - self._last > self._ttl:
            self.reset()

    def reset(self) -> None:
        self._turns, self._tainted, self._last = [], False, None

    def history(self) -> list[Message]:
        self._expire()
        return [m for turn in self._turns for m in turn]

    @property
    def tainted(self) -> bool:
        self._expire()
        return self._tainted

    def record(self, turn: list[Message], tainted: bool) -> None:
        self._expire()
        self._turns.append([_keep(m) for m in turn])
        self._tainted = self._tainted or tainted
        self._last = self._clock()
        while len(self._turns) > 1 and sum(len(t) for t in self._turns) > self._max:
            self._turns.pop(0)
