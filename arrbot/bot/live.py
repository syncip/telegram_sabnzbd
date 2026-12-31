"""📶 Messages with a progress bar that fills up by itself.

Two kinds, both edited in place every few seconds (an edit makes no sound on the phone):
- card: "⬇️ Download gestartet: Dune" – one per wish and chat, until the title is in the library
- view: the /downloads overview, for some minutes after it was opened or refreshed

Kept in state.json (`State.live`), so a bar does not freeze after a restart. Radarr/Sonarr/SABnzbd are asked once
per round and only while there is something to show; a message is only edited when its content changed.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from ..core import downloads
from ..core.state import Store, Tracked, utcnow

log = logging.getLogger(__name__)

EVERY = 10  # seconds between two rounds
VIEW_FOR = timedelta(minutes=15)
CARD_FOR = timedelta(days=3)
GONE_FOR = timedelta(minutes=30)  # left the queue, but not imported: stop waiting then
PER_CHAT = 6  # edits per chat and round (Telegram allows about one per second)


def _at(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


class Live:
    def __init__(self, store: Store, send: Callable[..., Awaitable[int]], edit: Callable[..., Awaitable[None]],
                 delete: Callable[[int, int], Awaitable[None]], snapshot: Callable[[], Awaitable[downloads.Snapshot]],
                 view: Callable[..., Awaitable[tuple[str, Any]]]):
        self.store = store
        self.send, self.edit, self.delete = send, edit, delete  # HTML messages, set by the bot
        self.snapshot, self.view = snapshot, view
        self._busy = False
        self._quiet_until = utcnow()

    @property
    def items(self) -> list[dict]:
        return self.store.state.live

    # ---- cards ------------------------------------------------------------------------------------------
    async def start(self, t: Tracked, chat_id: int, text: str) -> None:
        """Send "Download gestartet" as a message with a bar. A bar of the same title further up goes away."""
        lines = [x for x in text.split("\n") if x.strip() and not x.startswith("⏱")]
        card = {"kind": "card", "chat": chat_id, "key": t.key, "title": t.title, "head": lines[:3],
                "at": utcnow().isoformat(), "pct": 0}
        try:
            body, _ = self._card(card, await self.snapshot())
        except Exception as e:  # noqa: BLE001 - the notice matters more than its bar
            log.info("Fortschritt von %s: %s", t.title, e)
            body = html.escape("\n".join(lines), quote=False)
        card["msg"], card["text"] = await self.send(chat_id, body), body
        for old in [c for c in self.items if c["kind"] == "card" and (c["chat"], c["key"]) == (chat_id, t.key)]:
            self.items.remove(old)
            try:
                await self.delete(chat_id, old["msg"])
            except TelegramError as e:
                log.info("Alte Fortschritts-Nachricht: %s", e)
        self.items.append(card)
        self.store.save()

    def _card(self, c: dict, snap: downloads.Snapshot) -> tuple[str, bool]:
        """(text, finished): what the card says now. Remembers in the card how far it was."""
        esc = lambda s: html.escape(str(s), quote=False)  # noqa: E731
        t, job = self.store.state.tracked.get(c["key"]), snap.jobs.get(c["key"]) or {}
        its = [i for i in snap.items if i.key == c["key"]]
        head = "\n".join([f"<b>{esc(c['head'][0])}</b>", *map(esc, c["head"][1:])])
        if its:
            c.pop("gone", None)
            it = downloads.combine(its, job)
            c["pct"] = it.pct or 0
            return f"{head}\n" + "\n".join(downloads.progress_lines(it)), False
        done = any(f.get("key") == c["key"] and f["at"] >= c["at"] for f in self.store.state.finished)
        got, want = len(job.get("imported") or []), len(job.get("grabbed") or [])
        if done and not job:
            return f"<b>✅ Fertig: {esc(c['title'])}</b>\n{downloads.fill(100)} 100 %", True
        if done and want:  # between two downloads of a series, or everything through and about to be summed up
            pct = 100 * got / want
            return f"{head}\n{downloads.fill(pct)} {pct:.0f} %\n📺 {got} von {want} Folgen fertig", False
        gone = _at(c.setdefault("gone", utcnow().isoformat()))
        if t is None and c["key"].startswith("sonarr"):
            return f"{head}\n🗑 Wird nicht mehr geladen.", True
        if t is not None and not t.grabbed:
            return f"{head}\n{downloads.fill(0)}\n🔁 Der Download war kaputt – ich hole Ersatz.", utcnow() - gone > GONE_FOR
        if utcnow() - gone > GONE_FOR:
            return f"{head}\nℹ️ Nicht mehr in der Warteschlange. Den Stand zeigt /downloads.", True
        if c.get("pct", 0) >= 90:
            return f"{head}\n{downloads.fill(100)} 100 %\n{downloads.IMPORT_TEXT}", False
        return f"{head}\n{downloads.fill(c.get('pct', 0))}\n⏳ Einen Moment, ich schaue nach dem Stand …", False

    # ---- the overview -----------------------------------------------------------------------------------
    def watch_view(self, chat_id: int, msg: int, viewer: int, show_all: bool, finished: bool, query: str | None,
                   text: str) -> None:
        """Keep this /downloads message up to date for a while; an older one in the same chat stops."""
        self.store.state.live = [c for c in self.items if c["kind"] != "view" or c["chat"] != chat_id]
        self.items.append({"kind": "view", "chat": chat_id, "msg": msg, "viewer": viewer, "all": show_all,
                           "fin": finished, "q": query, "text": text, "at": utcnow().isoformat()})

    # ---- the clock --------------------------------------------------------------------------------------
    async def tick(self) -> None:
        if self._busy or not self.items or utcnow() < self._quiet_until:
            return
        self._busy = True
        try:
            snap = await self.snapshot()
            edits: dict[int, int] = {}
            for c in list(self.items):
                if edits.get(c["chat"], 0) >= PER_CHAT:
                    continue
                if await self._refresh(c, snap):
                    edits[c["chat"]] = edits.get(c["chat"], 0) + 1
            if edits:
                self.items.sort(key=lambda c: c.get("edited", ""))  # many bars in one chat: take turns
        except RetryAfter as e:
            wait = e.retry_after if isinstance(e.retry_after, timedelta) else timedelta(seconds=e.retry_after)
            self._quiet_until = utcnow() + wait
            log.info("Telegram bremst: Fortschritt pausiert %s", wait)
        except Exception as e:  # noqa: BLE001 - e.g. Radarr is restarting: next round
            log.info("Fortschritt: %s: %s", type(e).__name__, e)
        finally:
            self._busy = False

    async def _refresh(self, c: dict, snap: downloads.Snapshot) -> bool:
        age, markup = utcnow() - _at(c["at"]), None
        if c["kind"] == "card":
            text, over = self._card(c, snap)
            over = over or age > CARD_FOR
        else:
            over = age > VIEW_FOR or not downloads.moving(snap, c["viewer"], c["all"], c["q"])
            text, markup = await self.view(c["viewer"], c["all"], c["fin"], c["q"], snap, not over)
        changed = downloads.without_time(text) != downloads.without_time(c.get("text") or "")
        if changed or over and c["kind"] == "view":
            try:
                await self.edit(c["chat"], c["msg"], text, markup)
            except RetryAfter:
                raise
            except Forbidden:
                over = True
            except BadRequest as e:
                if "not modified" not in str(e).lower():  # deleted by the user, too old …
                    log.info("Fortschritts-Nachricht: %s", e)
                    over = True
            except TelegramError as e:  # network: next round
                log.info("Fortschritts-Nachricht: %s", e)
                return True
            c["text"], c["edited"] = text, utcnow().isoformat()
        if over and c in self.items:
            self.items.remove(c)
        return changed
