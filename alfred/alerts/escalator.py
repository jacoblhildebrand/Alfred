"""
Escalation: urgent message first, loud alarm only if you haven't seen it.

The ladder
  1. Alfred sends the urgent message to your chat with a "Got it" button.
  2. If you don't tap it (or reply to anything) within `page_after_s`, Alfred sets off an alarm
     on your phone (a maximum-priority notification).
  3. The alarm repeats every `repeat_every_s`, up to `max_pages` times. Repeating is what makes
     this work on every phone, including ones that only ever ring once per notification.
  4. Pressing "Got it" or replying at any moment stops the ladder and clears the alarms
     from your phone.

Guard rails (all enforced here in code, none by a model):
  * Hard limits: alarms per hour and per day, plus a minimum gap between alarms (persisted, so
    a restart doesn't reset them).
  * Quiet hours: no alarms inside them.
  * What an alarm says is a short message YOU wrote in the settings, never email content.
  * Where an alarm goes isn't a parameter anywhere: it is fixed in the pager's setup.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, time as clock_time
from typing import Any, Callable

from alfred.alerts import Pager, PagerError
from alfred.core.interfaces import ApprovalRequest, Urgency
from alfred.core.state import StateStore

log = logging.getLogger("alfred.alerts")


@dataclass
class EscalationPolicy:
    page_after_s: float = 300.0
    repeat_every_s: float = 120.0
    max_pages: int = 5
    max_per_hour: int = 15
    max_per_day: int = 40
    min_gap_s: float = 30.0
    quiet_hours: tuple[clock_time, clock_time] | None = None
    message: str = "Alfred: you have an urgent message. Open Telegram."
    for_approvals: bool = False
    approval_page_after_s: float = 120.0
    approval_message: str = "Alfred needs your approval. Open Telegram."


class _NeverAcknowledged:
    async def wait(self, timeout: float) -> bool:
        await asyncio.sleep(max(timeout, 0.0))
        return False


def _in_window(moment: clock_time, window: tuple[clock_time, clock_time]) -> bool:
    start, end = window
    return (start <= moment < end) if start <= end else (moment >= start or moment < end)


class Escalator:
    def __init__(
        self,
        channel: Any,
        pager: Pager,
        policy: EscalationPolicy,
        store: StateStore,
        clock: Callable[[], float] = time.time,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._channel, self._pager, self._policy, self._store = channel, pager, policy, store
        self._clock, self._now = clock, now
        self._tasks: set[asyncio.Task] = set()
        self._warned = False

    # ------------------------------------------------------------------
    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("escalation task failed", exc_info=task.exception())

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    def _blocked(self) -> tuple[str, bool] | None:
        """(reason, final). A final block ends the ladder; a temporary one just skips this round."""
        p = self._policy
        if p.quiet_hours and _in_window(self._now().time(), p.quiet_hours):
            return "quiet hours", True
        t = self._clock()
        if self._store.pages_since(t - 3600) >= p.max_per_hour:
            return "the hourly alarm limit", True
        if self._store.pages_since(t - 86400) >= p.max_per_day:
            return "the daily alarm limit", True
        last = self._store.last_page()
        if last is not None and t - last < p.min_gap_s:
            return "an alarm was just sent", False
        return None

    async def _note(self, text: str) -> None:
        try:
            await self._channel.send_text(text, Urgency.LOW)
        except Exception as exc:
            log.warning("could not send alarm note: %s", exc)

    async def _withdraw_all(self, handles: list[str], timeout: float) -> None:
        for handle in handles:
            try:
                await asyncio.wait_for(self._pager.withdraw(handle), timeout)
            except Exception as exc:
                log.warning("could not clear an alarm: %s", exc)
        handles.clear()

    # ------------------------------------------------------------------
    async def alert(self, text: str) -> None:
        """Send an urgent message and start the ladder."""
        send = getattr(self._channel, "send_acknowledgeable", None)
        if send is None:
            if not self._warned:
                self._warned = True
                log.warning("this channel can't tell whether you saw an alert, so Alfred will not set off alarms")
            await self._channel.send_text(text, Urgency.URGENT)
            return
        ack = await send(text, Urgency.URGENT)
        self._spawn(self._ladder(self._policy.message, ack, self._policy.page_after_s))

    def watch_approval(self) -> asyncio.Task | None:
        """Called when an approval request is sent; cancel the returned task once it is answered."""
        if not self._policy.for_approvals:
            return None
        p = self._policy
        return self._spawn(self._ladder(p.approval_message, _NeverAcknowledged(), p.approval_page_after_s))

    async def _ladder(self, message: str, ack: Any, first_wait: float) -> None:
        p = self._policy
        handles: list[str] = []
        failure_noted = False
        try:
            if await ack.wait(first_wait):
                return
            for _ in range(max(p.max_pages, 1)):
                blocked = self._blocked()
                if blocked is not None and blocked[1]:
                    log.info("not sending alarms: %s", blocked[0])
                    return
                if blocked is None:
                    handle, problem = await self._send(message)
                    if handle is not None:
                        if not handles:
                            await self._note(f"I set off an alarm on your phone at {self._now():%H:%M} because the "
                                             "urgent message wasn't acknowledged. Tap Got it to stop it.")
                        handles.append(handle)
                    elif problem and not failure_noted:
                        failure_noted = True
                        await self._note(f"I tried to set off an alarm on your phone but couldn't ({problem})")
                if await ack.wait(p.repeat_every_s):
                    await self._withdraw_all(handles, 10.0)       # you saw it: clear the alarms
                    return
        except asyncio.CancelledError:
            await self._withdraw_all(handles, 3.0)               # the reason for alarming is gone
            raise

    async def _send(self, message: str) -> tuple[str | None, str | None]:
        try:
            handle = await self._pager.page(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("alarm could not be sent: %s", exc)
            return None, str(exc) if isinstance(exc, PagerError) else "an unexpected problem"
        self._store.record_page(self._clock())
        self._store.save()
        return handle, None


class EscalatingChannel:
    """Wraps a channel: urgent messages go through the escalation ladder, approval requests
    can optionally trigger alarms, and everything else passes straight through."""

    def __init__(self, inner: Any, escalator: Escalator) -> None:
        self._inner = inner
        self._esc = escalator

    @property
    def name(self) -> str:
        return self._inner.name

    async def send_text(self, text: str, urgency: Urgency = Urgency.NORMAL) -> None:
        if urgency is Urgency.URGENT:
            await self._esc.alert(text)
        else:
            await self._inner.send_text(text, urgency)

    async def send_voice(self, audio: bytes, mime: str) -> None:
        await self._inner.send_voice(audio, mime)

    async def request_approval(self, req: ApprovalRequest) -> str:
        watcher = self._esc.watch_approval()
        try:
            return await self._inner.request_approval(req)
        finally:
            if watcher is not None:
                watcher.cancel()

    def incoming(self) -> Any:
        return self._inner.incoming()

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)
