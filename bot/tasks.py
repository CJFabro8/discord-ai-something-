"""Fire-and-forget tasks that can't be garbage-collected mid-run.

asyncio only keeps weak references to tasks, so a task created with
``asyncio.create_task`` and not stored anywhere can disappear before it
finishes. ``spawn`` keeps a strong reference until the task is done and logs
any exception instead of letting it vanish silently.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Coroutine

log = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()


def spawn(coro: Coroutine[Any, Any, Any], name: str | None = None) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_done)
    return task


def _done(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Background task %s failed", task.get_name(), exc_info=exc)


def pending() -> int:
    return len(_tasks)
