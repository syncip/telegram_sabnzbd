"""Slow work a page needs but must not wait for: it runs in the background, meanwhile the old result is shown."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from ..sources.arr import ArrError
from ..sources.plex import PlexError
from .state import utcnow

log = logging.getLogger(__name__)

AGAIN = timedelta(minutes=1)  # after an error: not with every look at the page


class Later:
    def __init__(self, work: Callable[[], Awaitable[Any]], spawn: Callable[[Any], asyncio.Task], keep: timedelta, wait: float = 1.5):
        self.work, self.spawn, self.keep, self.wait = work, spawn, keep, wait
        self.value: Any = None
        self.at: datetime | None = None
        self.error = ""
        self.progress: tuple[str, int, int] = ("", 0, 0)  # what is happening, done, of (0: not known)
        self._tried: datetime | None = None
        self._task: asyncio.Task | None = None
        self._round = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def stale(self) -> bool:
        if self.error and self._tried:
            return self._tried + AGAIN <= utcnow()
        return self.at is None or self.at + self.keep <= utcnow()

    def step(self, text: str, done: int = 0, of: int = 0) -> None:
        self.progress = (text, done, of)

    def start(self) -> None:
        if not self.running:
            self.step("")
            self._task = self.spawn(self._run())

    def forget(self) -> None:
        """What is known is wrong now. Work that is running started too early and is done again."""
        self.value, self.at, self.error = None, None, ""
        self._round += 1

    async def _run(self) -> None:
        try:
            while True:
                now = self._round
                value = await self.work()
                if now == self._round:
                    break
            self.value, self.at, self.error = value, utcnow(), ""
        except (ArrError, PlexError) as e:
            self.error = str(e)
        except Exception as e:  # noqa: BLE001 - in the background nobody else would hear of it
            log.exception("Im Hintergrund")
            self.error = f"Abgebrochen ({type(e).__name__}). Mehr steht im Log."
        self._tried = utcnow()

    async def get(self) -> Any:
        """What is known, after a short moment at most. None: nothing yet."""
        if self.stale:
            self.start()
        if self.running:
            await asyncio.wait({self._task}, timeout=self.wait)  # type: ignore[arg-type]
        return self.value

    async def fresh(self) -> Any:
        """Looks now and waits for it: before anything is deleted."""
        if self.running:
            await asyncio.wait({self._task})  # type: ignore[arg-type]
        self.start()
        await asyncio.wait({self._task})  # type: ignore[arg-type]
        if self.error:
            raise ArrError(self.error)
        return self.value
