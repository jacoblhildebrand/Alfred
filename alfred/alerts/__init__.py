"""Alarms: the way Alfred gets your attention when a chat message isn't enough."""
from __future__ import annotations

from typing import Protocol


class PagerError(RuntimeError):
    """An alarm problem with a message that is safe to show the user."""


class Pager(Protocol):
    """Something that can set off an alarm on your phone. To add another way of alerting
    yourself (Pushover, a SIP call, anything), implement these two methods.

    Note what is NOT here: no destination. Whom to alert is fixed when the pager is set up
    (your own topic), so nothing a model or an email says can choose where an alarm goes."""

    async def page(self, message: str) -> str:
        """Send the alarm. Returns a handle for withdraw()."""
        ...

    async def withdraw(self, handle: str) -> None:
        """Best effort: clear that alarm from the phone (you acknowledged it)."""
        ...
