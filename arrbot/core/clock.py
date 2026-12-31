"""⏰ Schedules: jobs every n seconds or once a day, in the app's own event loop (no front end needed)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone, tzinfo
from typing import Any, Callable

log = logging.getLogger(__name__)


@dataclass
class Job:
    name: str
    run: Callable[[], Any]  # sync or async, no arguments
    every: float = 0  # seconds; 0 = daily at `at`
    first: float = 0
    at: time | None = None
    next: datetime | None = None  # for the status page
    last: datetime | None = None
    error: str = ""
    task: asyncio.Task | None = field(default=None, repr=False)


class Clock:
    def __init__(self, tz: tzinfo):
        self.tz = tz
        self.jobs: dict[str, Job] = {}
        self._on = False

    def every(self, name: str, run: Callable[[], Any], seconds: float, first: float = 0) -> None:
        self._add(Job(name, run, every=max(1.0, seconds), first=first))

    def daily(self, name: str, run: Callable[[], Any], at: time) -> None:
        self._add(Job(name, run, at=at))

    def _add(self, job: Job) -> None:
        if (old := self.jobs.get(job.name)) and old.task:
            old.task.cancel()
        self.jobs[job.name] = job
        if self._on:
            job.task = asyncio.get_running_loop().create_task(self._loop(job))

    def start(self) -> None:
        self._on = True
        for job in self.jobs.values():
            job.task = job.task or asyncio.get_running_loop().create_task(self._loop(job))

    async def stop(self) -> None:
        self._on = False
        tasks = [j.task for j in self.jobs.values() if j.task]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for j in self.jobs.values():
            j.task = None

    def next_daily(self, at: time, now: datetime) -> datetime:
        """The next time the wall clock shows `at` (also right across daylight saving changes)."""
        local = now.astimezone(self.tz)
        due = datetime.combine(local.date(), at, self.tz)
        if due.astimezone(timezone.utc) <= now:
            due = datetime.combine(local.date() + timedelta(days=1), at, self.tz)
        return due.astimezone(timezone.utc)

    async def _loop(self, job: Job) -> None:
        wait = job.first
        while True:
            now = datetime.now(timezone.utc)
            job.next = self.next_daily(job.at, now) if job.at else now + timedelta(seconds=wait)
            while (left := (job.next - datetime.now(timezone.utc)).total_seconds()) > 0:
                await asyncio.sleep(min(left, 3600))  # in pieces: the system clock may be set
            await self.fire(job)
            wait = job.every

    async def fire(self, job: Job) -> None:
        """One run. An error is logged and never ends the schedule."""
        job.last = datetime.now(timezone.utc)
        try:
            r = job.run()
            if asyncio.iscoroutine(r):
                await r
            job.error = ""
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            job.error = f"{type(e).__name__}: {e}"
            log.exception("Aufgabe %s", job.name)
