"""Qt slot decorator for coroutine methods whose calls can also be awaited.

Up to 0.28 qasync's asyncSlot returned the asyncio task it started. Since 0.29
it returns None, but this app also calls its slots directly, for example
``await self._load_containers()``. This decorator keeps returning the task and
works with either qasync version.
"""
from __future__ import annotations

import asyncio
import functools
import inspect
import sys

from PyQt6.QtCore import pyqtSlot

# The event loop only keeps weak references to tasks
_running: set[asyncio.Task] = set()


def _on_done(task: asyncio.Task) -> None:
    _running.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        sys.excepthook(type(exc), exc, exc.__traceback__)


def asyncSlot(*slot_args, **slot_kwargs):
    """Run an ``async def`` method as a Qt slot; calling it returns the task."""

    def decorator(fn):
        signature = inspect.signature(fn)

        @pyqtSlot(*slot_args, **slot_kwargs)
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            # Signals may pass more arguments than the slot takes, e.g. the
            # "checked" flag of clicked. Drop trailing ones until it fits.
            while True:
                try:
                    signature.bind(*args, **kwargs)
                    break
                except TypeError:
                    if not args:
                        raise
                    args = args[:-1]
            task = asyncio.ensure_future(fn(*args, **kwargs))
            _running.add(task)
            task.add_done_callback(_on_done)
            return task

        return wrapper

    return decorator
