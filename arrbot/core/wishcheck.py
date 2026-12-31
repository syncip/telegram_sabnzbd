"""Is a wish still open? Every open wish against what is really there: Radarr, Sonarr, Chaptarr, Plex and Jellyfin.

What was asked for: the seasons somebody named, else what Sonarr watches ("only season 1" is done with season 1). Better quality than asked
for is fine. Closing only ends the search, nothing is deleted. By itself (switch) only what is clearly there is closed."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..sources.arr import ArrError
from ..sources.plex import PlexError
from . import books as bk
from . import german
from .compare import OK, Want, describe, file_res, language, want_of
from .servers import Contents, File
from .state import Tracked, utcnow

log = logging.getLogger(__name__)

DONE, MORE, LESS, DOUBT, PART, OPEN = "fertig", "mehr", "reicht", "unklar", "teils", "offen"
STATES = {DONE: ("schon da", "ok"), MORE: ("mehr als gewünscht", "warn"), LESS: ("reicht, besser wird gesucht", "warn"), DOUBT: ("unklar", "warn"), PART: ("teilweise da", "warn"), OPEN: ("bleibt offen", "off")}
EVERY = timedelta(hours=12)
FRESH = timedelta(minutes=15)  # opening the page checks again when the result is older


@dataclass
class Verdict:
    key: str  # radarr:12 | sonarr:7 | chaptarr:501 | buch:<time of the wish>, as in overview.Wish
    kind: str  # movie | series | book
    arr_id: int
    title: str
    year: int | None
    state: str
    asked: str  # "1080p, Deutsch" | "Staffel 1, 1080p, Deutsch"
    text: str
    owners: list[int] = field(default_factory=list)
    episodes: list[int] = field(default_factory=list)  # series: these are there, Sonarr does not have to look for them
    only: list[int] = field(default_factory=list)  # series: seasons that were asked for, Sonarr looks for more
    pending: str = ""  # book: the wish made here

    @property
    def name(self) -> str:
        return f"{self.title} ({self.year})" if self.year and self.kind == "movie" else self.title


def seasons_text(ns: list[int]) -> str:
    """[1, 2, 3, 5] -> "Staffel 1 bis 3, 5"."""
    out: list[list[int]] = []
    for n in sorted(ns):
        if out and out[-1][1] == n - 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return "Staffel " + ", ".join(str(a) if a == b else f"{a} bis {b}" if b > a + 1 else f"{a}, {b}" for a, b in out)


def aired(e: dict, now: datetime) -> bool:
    try:
        return datetime.fromisoformat((e.get("airDateUtc") or "").replace("Z", "+00:00")) <= now
    except ValueError:
        return False


def judge(files: list[File], want: Want) -> tuple[str, str]:
    """Files on the media server against the wish: (DONE | LESS | DOUBT | OPEN, the best one in words). Better than asked for is fine."""
    best: tuple[int, int, str] | None = None
    for f in files:
        sound = 2 if not want.langs or f.langs is not None and all(x in f.langs for x in want.langs) else 1 if f.langs is None else 0
        rank = 0 if sound == 0 or f.res and f.res < want.low else 1 if sound == 1 or (not f.res and want.res) else 2 if f.res < want.res else 3
        new = (rank, f.res, describe(f.res, f.langs))
        best = max(best, new) if best else new
    if best is None:
        return OPEN, ""
    return (OPEN, DOUBT, LESS, DONE)[best[0]], best[2]


class WishCheck:
    def __init__(self, hub: Any):
        self.hub, self.db = hub, hub.db
        self.running = False

    # ---- results --------------------------------------------------------------------------------------------------------
    @property
    def last(self) -> dict:
        """{at, error}"""
        return self.db.get("wishcheck_last") or {}

    @property
    def auto(self) -> bool:
        return bool(self.db.get("wishcheck_auto"))

    @auto.setter
    def auto(self, on: bool) -> None:
        self.db.set("wishcheck_auto", bool(on))

    def rows(self) -> list[Verdict]:
        return [Verdict(**x) for x in self.db.get("wishcheck_rows") or []]

    def _save(self, rows: list[Verdict]) -> None:
        self.db.set("wishcheck_rows", [asdict(v) for v in rows])

    def kept(self) -> set[str]:
        """"Offen lassen": key and state somebody has already decided about."""
        return set(self.db.get("wishcheck_kept") or [])

    def keep(self, v: Verdict, on: bool = True) -> None:
        k = f"{v.key}|{v.state}"
        self.db.set("wishcheck_kept", sorted(self.kept() | {k} if on else self.kept() - {k}))

    def is_kept(self, v: Verdict) -> bool:
        return f"{v.key}|{v.state}" in self.kept()

    def closable(self, uid: int | None = None) -> list[Verdict]:
        return [v for v in self.rows() if v.state in (DONE, MORE) and not self.is_kept(v) and (uid is None or uid in v.owners)]

    def stale(self, after: timedelta = FRESH) -> bool:
        at = self.last.get("at")
        return not at or datetime.fromisoformat(at) + after <= utcnow()

    # ---- looking ----------------------------------------------------------------------------------------------------------
    async def tick(self) -> None:
        if self.stale(EVERY):
            await self.run()

    async def run(self) -> None:
        if self.running:
            return
        self.running = True
        errors: list[str] = []
        try:
            there = Contents()
            try:
                there = await self.hub.servers.contents()
            except PlexError as e:
                errors.append(f"{e} Was dort liegt, zählt gerade nicht mit.")
            old = {v.kind: [] for v in self.rows()}
            for v in self.rows():
                old[v.kind].append(v)
            rows: list[Verdict] = []
            for kind, look in (("movie", self._movies), ("series", self._all_series), ("book", self._books)):
                try:
                    rows += await look(there)
                except ArrError as e:
                    errors.append(str(e))
                    rows += old.get(kind, [])  # better the old answer than none
            self._save(rows)
            now = {f"{v.key}|{v.state}" for v in rows}
            self.db.set("wishcheck_kept", sorted(self.kept() & now))
            self.db.set("wishcheck_last", {"at": utcnow().isoformat(), "error": " ".join(errors)})
            if self.auto and not errors:
                for v in rows:
                    if v.state == DONE and not self.is_kept(v):
                        try:
                            await self.close(v)
                        except ArrError as e:
                            log.info("Wunsch schließen, %s: %s", v.title, e)
        except Exception as e:  # noqa: BLE001 - runs in the background, the page shows it
            log.exception("Wünsche prüfen")
            self.db.set("wishcheck_last", {"at": utcnow().isoformat(), "error": f"Die Prüfung ist abgebrochen ({type(e).__name__})."})
        finally:
            self.running = False

    def _open(self, service: str, item: dict) -> Tracked | None:
        t = self.hub.store.state.tracked.get(f"{service}:{item['id']}")
        return t if t and not t.completed else None

    async def _movies(self, there: Contents) -> list[Verdict]:
        radarr = self.hub.radarr
        if radarr is None:
            return []
        wants = {p["id"]: want_of(p) for p in await radarr.quality_profiles()}
        out = []
        for m in await radarr.library():
            t, has = self._open("radarr", m), bool(m.get("hasFile"))
            if not (t or m.get("monitored") and not has):
                continue
            want = wants.get(m.get("qualityProfileId") or 0) or Want([], 0, 0, "egal")
            v = Verdict(f"radarr:{m['id']}", "movie", m["id"], m.get("title") or "?", m.get("year"), OPEN, want.text, "",
                        sorted(self.hub.store.owners("movie", m.get("tmdbId"), f"radarr:{m['id']}")))
            seen = there.titles.get(("movie", m.get("tmdbId") or 0))
            f = m.get("movieFile") or {}
            if has:
                got = describe(file_res(f), german.file_langs(f))
                res = file_res(f) or want.res
                v.state = OPEN if language(want, f, None) != OK or res < want.low else LESS if res < want.res else DONE
                v.text = f"In Radarr liegt nur {got}." if v.state == OPEN else f"Liegt in Radarr: {got}."
            if v.state != DONE and seen and seen.files:
                state, got = judge(seen.files, want)
                where = f"In {' und '.join(seen.on)}"
                if state in (DONE, LESS):
                    v.state, v.text = state, f"{where}: {got}."
                elif state == DOUBT and v.state != LESS:
                    v.state, v.text = DOUBT, f"{where} liegt {got}. Ob das passt, ist nicht sicher."
                elif v.state == OPEN:
                    v.text = f"{where} liegt nur {got}."
            if not v.text:
                v.text = "Noch nicht erschienen." if m.get("isAvailable") is False else "Noch nirgends vorhanden."
            out.append(v)
        return out

    async def _all_series(self, there: Contents) -> list[Verdict]:
        sonarr = self.hub.sonarr
        if sonarr is None:
            return []
        wants = {p["id"]: want_of(p) for p in await sonarr.quality_profiles()}
        sem = asyncio.Semaphore(4)

        async def one(s: dict) -> Verdict | None:
            st = s.get("statistics") or {}
            missing = s.get("monitored") and (st.get("episodeCount") or 0) > (st.get("episodeFileCount") or 0)
            if not (missing or self._open("sonarr", s)):
                return None
            async with sem:
                episodes = await sonarr.episodes(s["id"])
            return self._series(s, episodes, wants.get(s.get("qualityProfileId") or 0) or Want([], 0, 0, "egal"), there)

        return [v for v in await asyncio.gather(*(one(s) for s in await sonarr.library())) if v]

    def _series(self, s: dict, episodes: list[dict], want: Want, there: Contents) -> Verdict | None:
        now, key = utcnow(), f"sonarr:{s['id']}"
        asked = self.hub.store.seasons_asked(s.get("tvdbId"))
        watched = [e for e in episodes if e.get("monitored") and e.get("seasonNumber", 0) > 0] if s.get("monitored") else []
        mine = [e for e in watched if not asked or e["seasonNumber"] in asked]
        extra = sorted({e["seasonNumber"] for e in watched if asked and e["seasonNumber"] not in asked and not e.get("hasFile")})
        seasons = asked or sorted({e["seasonNumber"] for e in mine})
        every = {e["seasonNumber"] for e in episodes if e.get("seasonNumber", 0) > 0}
        what = "ganze Serie" if every and set(seasons) == every else seasons_text(seasons) if seasons else "Serie"
        v = Verdict(key, "series", s["id"], s.get("title") or "?", s.get("year"), OPEN, f"{what}, {want.text}" if want.text != "egal" else what, "",
                    sorted(self.hub.store.owners("series", s.get("tvdbId"), key)), only=asked if extra else [])
        seen = there.titles.get(("series", s.get("tvdbId") or 0))
        missing = [e for e in mine if not e.get("hasFile") and aired(e, now)]
        later = any(not e.get("hasFile") and not aired(e, now) for e in mine)
        by: dict[str, list[dict]] = {DONE: [], LESS: [], DOUBT: [], OPEN: []}
        low: list[str] = []
        for e in missing:
            state, got = judge(seen.episodes.get((e["seasonNumber"], e["episodeNumber"]), []) if seen else [], want)
            by[state].append(e)
            if got and state != DONE:
                low.append(got)
        v.episodes = [e["id"] for e in by[DONE]]
        where = f"in {' und '.join(seen.on)}" if seen else ""
        code = lambda es: ", ".join(f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}" for e in es[:4]) + (f" und {len(es) - 4} weitere" if len(es) > 4 else "")  # noqa: E731
        n = len(missing)
        if not watched:
            if not any(e.get("hasFile") for e in episodes):
                v.text = "Sonarr sucht diese Serie nicht."
                return v
            v.state, v.text = DONE, "Sonarr sucht hier nichts mehr, alles Gewünschte ist da."
        elif not missing:
            v.state, v.text = (OPEN, "Alles Erschienene ist da, weitere Folgen kommen noch.") if later else (DONE, f"{what[0].upper()}{what[1:]} ist vollständig.")
        elif len(by[DONE]) == n:
            v.state = PART if later else DONE
            v.text = f"Die {n} Folgen, die Sonarr sucht, sind schon {where}." if n > 1 else f"{code(missing)} ist schon {where}."
            v.text += " Weitere Folgen kommen noch." if later else ""
        elif by[LESS] and len(by[DONE]) + len(by[LESS]) == n and not later:
            v.state, v.episodes = LESS, [e["id"] for e in missing]
            v.text = f"{code(missing)} {'sind' if n > 1 else 'ist'} schon {where}, aber nur {low[0]}."
        elif by[DONE]:
            v.state, v.text = PART, f"{len(by[DONE])} von {n} gesuchten Folgen {'sind' if len(by[DONE]) > 1 else 'ist'} schon {where}. Es fehlen: {code(by[OPEN] + by[DOUBT] + by[LESS])}."
        elif by[DOUBT] and not by[OPEN]:
            v.state, v.text = DOUBT, f"{code(missing)} {'liegen' if n > 1 else 'liegt'} {where}: {low[0]}. Ob das passt, ist nicht sicher."
        else:
            v.text = f"Es {'fehlen' if n > 1 else 'fehlt'} {code(missing)}." + (f" {where[0].upper()}{where[1:]} liegt nur {low[0]}." if low else "")
        if extra:
            if v.state == DONE:
                v.state = MORE
            v.text += f" Sonarr sucht auch {seasons_text(extra)}, gewünscht war nur {seasons_text(asked)}."
        return v

    async def _books(self, _: Contents) -> list[Verdict]:
        t = self.hub.tools
        if t.chaptarr is None:
            return []
        lib = await t.chaptarr.library()
        try:
            heard = {bk._key(b) for b in await t.chaptarr.library("audiobook") if bk.has_file(b) and b.get("mediaType", "audiobook") == "audiobook"}
        except ArrError:
            heard = set()
        ix = bk.lib_index(lib)
        there = {bk._key(b): b for b in lib if bk.has_file(b)}
        out, done = [], set()

        def one(key: str, book: dict | None, title: str, owners: list[int], pending: str = "") -> None:
            k = bk._key(book) if book else None
            v = Verdict(key, "book", (book or {}).get("id") or 0, title, None, OPEN, "E-Book", "Noch nicht in Chaptarr.", owners, pending=pending)
            if book and bk.has_file(book):
                v.state, v.text = DONE, "Liegt in Chaptarr."
            elif k in there:
                v.state, v.text = DONE, "Liegt in einer anderen Ausgabe in Chaptarr."
            elif book:
                v.text = ("Nur als Hörbuch da." if k in heard else "Fehlt in Chaptarr.") + ("" if book.get("monitored") else " Chaptarr sucht nicht danach.")
            out.append(v)

        for p in t.books.items if t.books is not None else []:
            name, _, author = re.sub(r" \(\d{4}\)$", "", p.title).partition(" – ")
            book = bk.lib_find(ix, p.book_id, p.ref.get("foreignBookId"), p.ref.get("title") or name, author)
            if book:
                done.add(book["id"])
            one(f"buch:{p.at}", book, p.title, [p.chat_id], p.at)
        for b in lib:
            if b.get("id") not in done and wanted_book(b):
                one(f"chaptarr:{b['id']}", b, bk.label(b), [])
        return out

    # ---- closing ------------------------------------------------------------------------------------------------------------
    async def close(self, v: Verdict, by: int | None = None) -> str:
        """End the search for what is there. by: who pressed the button (is not told again)."""
        store = self.hub.store
        if v.kind == "movie":
            m = await self.hub.radarr.get(v.arr_id)
            if m.get("monitored") and (not m.get("hasFile") or v.state == LESS):
                await self.hub.radarr.set_monitored(v.arr_id, False)
        elif v.kind == "series":
            await self.hub.sonarr.set_episodes_monitored(v.episodes, False)
            if v.only:
                await self.hub.sonarr.only_seasons(v.arr_id, v.only)
        else:
            t = self.hub.tools
            if v.arr_id:
                await t.chaptarr.unwant(v.arr_id)
            for p in [p for p in t.books.items if v.pending and p.at == v.pending]:
                t.books.remove(p)
        self._save([x for x in self.rows() if x.key != v.key])
        self.db.event(v.key, f"Wunsch geprüft: {v.text}")
        if v.state in (PART, OPEN):
            return f"„{v.title}“: Vorhandenes wird nicht mehr gesucht."
        if v.kind != "book":
            if t := store.state.tracked.get(v.key):
                store.finish(t, v.title)
            store.forget(v.key)
        for uid in v.owners:
            if uid != by and self.hub.users.is_allowed(uid):
                await self.hub.say(uid, f"„{v.title}“ ist schon da. Dein Wunsch ist damit erfüllt. {v.text}")
        return f"„{v.title}“ ist geschlossen."


def wanted_book(b: dict) -> bool:
    """Chaptarr looks for it: book and author are watched, and there is no file."""
    return bool(b.get("monitored")) and not bk.has_file(b) and (b.get("author") or {}).get("monitored") is not False

