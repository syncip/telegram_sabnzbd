"""What the web page shows: every open wish with its state and next search, the library, what is loading, what comes next.

Reads Radarr/Sonarr through a short cache (the page refreshes itself every few seconds). Call `forget()` after a change."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from ..sources.arr import ArrError
from . import books, downloads, qprofiles
from .state import Tracked, utcnow
from .wishcheck import wanted_book

log = logging.getLogger(__name__)

KEEP = 20.0  # seconds
SEARCHING, LOADING, UPCOMING, PROBLEM, PAUSED = "sucht", "laedt", "kommt", "problem", "pause"
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]
DAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def parse(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@dataclass
class Wish:
    key: str  # radarr:12 | sonarr:7 | chaptarr:501 | buch:<time of a book wish made here>
    kind: str  # movie | series | book
    arr_id: int
    title: str
    year: int | None
    state: str
    why: str = ""
    owners: list[int] = field(default_factory=list)
    next_try: datetime | None = None  # None while searching: only Radarr/Sonarr search
    tries: int = 0
    day: date | None = None  # upcoming: release date
    missing: int = 0  # series: aired episodes without a file
    pct: float | None = None
    eta: str = ""
    added: str = ""
    followed: bool = False  # a wish made here (the autopilot looks after it)
    files: bool = False  # something of it is there already: deleting the wish must not touch it

    @property
    def url(self) -> str:
        return f"/titel/{self.kind}/{self.arr_id}" if self.kind != "book" else ""

    @property
    def what(self) -> str:
        if self.kind != "series":
            return "Film" if self.kind == "movie" else "Buch"
        return f"Serie, {self.missing} Folge{'n' if self.missing != 1 else ''} fehl{'en' if self.missing != 1 else 't'}" if self.missing else "Serie"


@dataclass
class Tile:
    kind: str
    arr_id: int
    title: str
    year: int | None
    have: int
    want: int
    sub: str
    added: str
    size: float
    monitored: bool

    @property
    def complete(self) -> bool:
        return self.have >= self.want and self.have > 0

    @property
    def pct(self) -> int:
        return int(100 * self.have / self.want) if self.want else 100 if self.have else 0

    @property
    def line(self) -> str:
        if self.kind == "movie":
            return "Vorhanden" if self.have else "Fehlt"
        return f"{self.have} von {self.want} Folgen" if not self.complete else "Vollständig"


def movie_day(m: dict) -> date | None:
    """The first day a movie can be had in good quality."""
    days = [d.date() for d in (parse(m.get("digitalRelease")), parse(m.get("physicalRelease"))) if d]
    return min(days, default=None)


def resolution(m: dict) -> int:
    return int((((m.get("movieFile") or {}).get("quality") or {}).get("quality") or {}).get("resolution") or 0)


def res_label(r: int | None) -> str:
    return {0: "", 2160: "4K"}.get(r or 0, f"{r}p")


class Overview:
    def __init__(self, hub: Any):
        self.hub = hub
        self._cache: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.shown: dict[str, list[dict]] = {}  # lists somebody may pick from next (versions, books), newest last
        self.deleting: dict[str, int] | None = None  # duplicates being deleted: {"n": done, "of": all}
        self.errors: dict[str, str] = {}  # service -> why it does not answer

    def forget(self) -> None:
        self._cache.clear()

    async def cached(self, name: str, load: Callable[[], Awaitable[Any]], keep: float = KEEP) -> Any:
        loop = asyncio.get_running_loop()
        async with self._locks.setdefault(name, asyncio.Lock()):
            hit = self._cache.get(name)
            if hit and loop.time() - hit[0] < keep:
                return hit[1]
            value = await load()
            for old in [k for k, (t, _) in self._cache.items() if loop.time() - t > 3600]:
                del self._cache[old]
            self._cache[name] = (loop.time(), value)
            return value

    def show(self, name: str, items: list[dict]) -> None:
        self.shown.pop(name, None)
        self.shown[name] = items
        while len(self.shown) > 100:
            self.shown.pop(next(iter(self.shown)))

    async def _arr(self, name: str, svc: Any, load: Callable[[], Awaitable[Any]]) -> Any:
        """[] and a note instead of an error: one service that is down must not empty the whole page."""
        if svc is None:
            return []
        try:
            out = await self.cached(name, load)
            self.errors.pop(svc.kind, None)
            return out
        except ArrError as e:
            log.info("%s: %s", name, e)
            self.errors[svc.kind] = f"{svc.kind} antwortet gerade nicht."
            return []

    async def movies(self) -> list[dict]:
        r = self.hub.radarr
        return await self._arr("movies", r, lambda: r.library())

    async def series(self) -> list[dict]:
        s = self.hub.sonarr
        return await self._arr("series", s, lambda: s.library())

    async def books(self) -> list[dict]:
        c = self.hub.tools.chaptarr
        return await self._arr("books", c, lambda: c.library())

    async def downloads(self) -> downloads.Snapshot:
        try:
            return await self.cached("downloads", self.hub.downloads_snapshot, 3)
        except ArrError as e:
            log.info("Downloads: %s", e)
            self.errors[str(e).split(" ", 1)[0]] = "Radarr oder Sonarr antwortet gerade nicht."
            return downloads.Snapshot([], [], list(reversed(self.hub.store.state.finished)))

    async def profiles(self, kind: str) -> list[dict]:
        svc = self.hub.radarr if kind == "movie" else self.hub.sonarr
        return await self._arr(f"profiles-{kind}", svc, lambda: svc.quality_profiles())

    # ---- who asked for it -----------------------------------------------------------------------------------
    def owners(self, kind: str, item: dict) -> list[int]:
        key = f"{'radarr' if kind == 'movie' else 'sonarr'}:{item.get('id')}"
        ext = item.get("tmdbId") if kind == "movie" else item.get("tvdbId")
        return sorted(self.hub.store.owners(kind, ext, key))

    # ---- wishes -----------------------------------------------------------------------------------------------
    async def wishes(self, uid: int | None = None) -> list[Wish]:
        """Everything that is wanted and not there yet. uid: only what this user asked for."""
        movies, series, shelf, snap = await asyncio.gather(self.movies(), self.series(), self.books(), self.downloads())
        st = self.hub.store.state
        loading: dict[str, list[downloads.Item]] = {}
        for i in snap.items:
            loading.setdefault(i.key, []).append(i)
        out = []
        for kind, items in (("movie", movies), ("series", series)):
            for m in items:
                w = self._wish(kind, m, st.tracked.get(f"{'radarr' if kind == 'movie' else 'sonarr'}:{m['id']}"), loading, snap)
                if w and (uid is None or uid in w.owners):
                    out.append(w)
        out += [w for w in self._books(shelf, loading, snap) if uid is None or uid in w.owners]
        order = {PROBLEM: 0, LOADING: 1, SEARCHING: 2, UPCOMING: 3, PAUSED: 4}
        far = datetime.max.replace(tzinfo=timezone.utc)
        return sorted(out, key=lambda w: (order[w.state], w.next_try or far, w.day or date.max, w.title.lower()))

    def _books(self, shelf: list[dict], loading: dict, snap: downloads.Snapshot) -> list[Wish]:
        """Book wishes made here, and what Chaptarr looks for by itself."""
        out, known, by = [], {b.get("id"): b for b in shelf}, set()
        for p in self.hub.tools.books.items if self.hub.tools.books is not None else []:
            by.add(p.book_id)
            w = Wish(f"buch:{p.at}", "book", p.book_id, p.title, None, SEARCHING, "Chaptarr sucht" if p.book_id else "Chaptarr lädt noch die Buchdaten",
                     [p.chat_id], tries=p.tries, added=p.at, followed=True)
            if p.next_try and not p.next_try.startswith("9999"):
                w.next_try = parse(p.next_try)
            if p.nzo:
                w.state, w.why = LOADING, "lädt"
            out.append(self._book_state(w, known.get(p.book_id) or {}, loading, snap))
        for b in shelf:
            if b.get("id") not in by and wanted_book(b):
                out.append(self._book_state(Wish(f"chaptarr:{b['id']}", "book", b["id"], books.label(b), None, SEARCHING,
                                                 "Chaptarr sucht bei neuen Veröffentlichungen", added=b.get("added") or ""), b, loading, snap))
        return out

    def _book_state(self, w: Wish, b: dict, loading: dict, snap: downloads.Snapshot) -> Wish:
        day = parse(b.get("releaseDate"))
        if items := loading.get(f"chaptarr:{w.arr_id}"):
            one = downloads.combine(items, snap.jobs.get(items[0].key))
            w.pct, w.eta = one.pct, one.eta or ""
            w.state = PROBLEM if one.state == downloads.PROBLEM else LOADING
            w.why = downloads.problem_text(one.problems[0] if one.problems else "") if w.state == PROBLEM else one.eta or "lädt"
        elif w.state == SEARCHING and day and day > utcnow():
            w.state, w.day = UPCOMING, day.date()
            w.why = f"erscheint am {self.long(w.day)}"
        return w

    def _wish(self, kind: str, m: dict, t: Tracked | None, loading: dict, snap: downloads.Snapshot) -> Wish | None:
        key = f"{'radarr' if kind == 'movie' else 'sonarr'}:{m['id']}"
        svc = "Radarr" if kind == "movie" else "Sonarr"
        w = Wish(key, kind, m["id"], m.get("title") or "?", m.get("year") or None, SEARCHING, owners=self.owners(kind, m),
                 added=(t.added_at if t else m.get("added") or ""), followed=t is not None)
        if t and kind == "movie":  # the German name it was wished under
            w.title = t.title.rsplit(" (", 1)[0] if t.title.endswith(")") else t.title
        elif t:
            w.title = t.title
        if kind == "movie":
            w.files = bool(m.get("hasFile"))
            if w.files and key not in loading:
                return None
        else:
            stats = m.get("statistics") or {}
            w.files = bool(stats.get("episodeFileCount"))
            w.missing = max(0, (stats.get("episodeCount") or 0) - (stats.get("episodeFileCount") or 0))
        if key in loading:
            one = downloads.combine(loading[key], snap.jobs.get(key))
            w.pct, w.eta = one.pct, one.eta or ""
            w.state = PROBLEM if one.state == downloads.PROBLEM else LOADING
            w.why = (downloads.problem_text(one.problems[0] if one.problems else "") if w.state == PROBLEM
                     else {downloads.IMPORTING: "wird einsortiert", downloads.PAUSED: "angehalten in SABnzbd",
                           downloads.QUEUED: "wartet in SABnzbd"}.get(one.state, one.eta or "lädt"))
            return w
        if key in self.hub.store.state.paused:
            until = parse(self.hub.store.state.paused[key].get("until"))
            w.state, w.next_try = PAUSED, until
            w.why = f"Suche pausiert, weiter am {until.astimezone(self.hub.tz):%d.%m.}" if until else "Suche pausiert"
            return w
        if not m.get("monitored"):
            if t is None or t.completed:
                return None
            w.state, w.why = PROBLEM, f"In {svc} nicht überwacht, darum lädt nichts"
            return w
        if kind == "movie" and m.get("isAvailable") is False:
            w.state, w.day = UPCOMING, movie_day(m)
            w.why = f"erscheint am {self.long(w.day)}" if w.day else "Termin noch nicht bekannt, wird täglich geprüft"
            return w
        if kind == "series" and not w.missing:
            nxt = parse(m.get("nextAiring") or (m.get("statistics") or {}).get("nextAiring"))
            if not nxt or (t is None and not w.owners):
                return None
            w.state, w.day, w.why = UPCOMING, nxt.astimezone(self.hub.tz).date(), "nächste Folge"
            return w
        w.tries = t.tries if t else 0
        if t and t.next_try and not t.next_try.startswith("9999"):
            w.next_try = parse(t.next_try)
        last = self.hub.db.events(key)
        note = next((e["text"] for e in last if not e["text"].startswith(("⬇", "✅", "❌"))), "")
        w.why = note or (f"{svc} sucht" if t else f"{svc} sucht bei neuen Veröffentlichungen")
        return w

    def long(self, d: date | None) -> str:
        if d is None:
            return ""
        return f"{d.day}. {MONTHS[d.month - 1]}" + (f" {d.year}" if d.year != datetime.now(self.hub.tz).year else "")

    # ---- library ---------------------------------------------------------------------------------------------------
    async def tiles(self) -> list[Tile]:
        movies, series = await asyncio.gather(self.movies(), self.series())
        out = [Tile("movie", m["id"], m.get("title") or "?", m.get("year"), int(bool(m.get("hasFile"))), 1,
                    " · ".join(x for x in ("Film", res_label(resolution(m))) if x), m.get("added") or "", m.get("sizeOnDisk") or 0,
                    bool(m.get("monitored"))) for m in movies]
        for s in series:
            st = s.get("statistics") or {}
            n = sum(1 for x in s.get("seasons") or [] if x.get("seasonNumber", 0) > 0)
            out.append(Tile("series", s["id"], s.get("title") or "?", s.get("year"), st.get("episodeFileCount") or 0,
                            max(st.get("episodeCount") or 0, st.get("episodeFileCount") or 0), f"{n} Staffel{'n' if n != 1 else ''}",
                            s.get("added") or "", st.get("sizeOnDisk") or 0, bool(s.get("monitored"))))
        return sorted(out, key=lambda t: self.sort_key(t.title))

    @staticmethod
    def sort_key(title: str) -> str:
        low = title.lower()
        for a in ("der ", "die ", "das ", "the "):
            low = low.removeprefix(a) if low.startswith(a) else low
        return low.translate(str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss"}))

    # ---- numbers ------------------------------------------------------------------------------------------------------
    def arrived_today(self, uid: int | None) -> list[dict]:
        today = datetime.now(self.hub.tz).date()
        out, seen = [], set()
        for f in reversed(self.hub.store.state.finished):
            at = parse(f.get("at"))
            if at and at.astimezone(self.hub.tz).date() == today and f["title"] not in seen and (uid is None or uid in f["chat_ids"]):
                seen.add(f["title"])
                out.append(f)
        return out

    def when(self, at: datetime | None) -> str:
        """"in 25 Min", "heute 20:15", "morgen 09:00", "Fr 09:00", "12. Januar"."""
        if at is None:
            return ""
        now, tz = utcnow(), self.hub.tz
        left = at - now
        if left < timedelta(minutes=1):
            return "gleich"
        if left < timedelta(hours=1):
            return f"in {max(1, int(left.total_seconds() // 60))} Min"
        local, days = at.astimezone(tz), (at.astimezone(tz).date() - now.astimezone(tz).date()).days
        if days == 0:
            return f"heute {local:%H:%M}"
        if days == 1:
            return f"morgen {local:%H:%M}"
        return f"{DAYS[local.weekday()]} {local:%H:%M}" if days < 7 else self.long(local.date())

    def ago(self, raw: str | datetime | None) -> str:
        """"heute 14:05", "gestern", "Mo, 28.12."."""
        at = parse(raw) if isinstance(raw, str) else raw
        if at is None:
            return ""
        local = at.astimezone(self.hub.tz)
        days = (datetime.now(self.hub.tz).date() - local.date()).days
        if days <= 0:
            return f"heute {local:%H:%M}"
        if days == 1:
            return f"gestern {local:%H:%M}"
        return f"{DAYS[local.weekday()]}, {local:%d.%m.}" + (f"{local:%Y}" if days > 300 else "")

    async def profile_of(self, kind: str, item: dict) -> dict:
        return next((p for p in await self.profiles(kind) if p.get("id") == item.get("qualityProfileId")), {})

    @staticmethod
    def max_res(profile: dict) -> int:
        return qprofiles.max_resolution(profile) if profile else 0
