"""Run blocking calls without ever keeping the program alive at exit."""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable


async def run_blocking(fn: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking call on a DAEMON thread and await its result.

    asyncio.to_thread uses non-daemon workers that Python waits for at exit, so a
    30-second network poll or a long transcription would delay Ctrl+C. A daemon
    thread is simply abandoned when the program exits. If the awaiting task is
    cancelled, the thread's eventual result is discarded.
    """
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    def deliver(setter: Callable[[Any], None], value: Any) -> None:
        if not fut.done():
            setter(value)

    def work() -> None:
        try:
            result = fn(*args)
        except BaseException as exc:  # noqa: BLE001 - forwarded to the awaiting task
            outcome = (fut.set_exception, exc)
        else:
            outcome = (fut.set_result, result)
        try:
            loop.call_soon_threadsafe(deliver, *outcome)
        except RuntimeError:          # event loop already closed
            pass

    threading.Thread(target=work, daemon=True).start()
    return await fut
