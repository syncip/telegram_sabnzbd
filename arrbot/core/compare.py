"""The comparison ("Abgleich"): what the profile wants, what Radarr/Sonarr say, what Plex and Jellyfin really show.

Once a day, a few minutes after an import and on request. What may happen by itself is switched one by one (`options`).
A file is only replaced once the new one is loaded: `Swap` waits for the download and then imports it over the old one."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from ..sources.arr import ArrError
from ..sources.plex import PlexError
from . import german, manage
from .autopilot import BROKEN, MAX_GB, Autopilot, drop, reasons, stuck
from .db import Database
from .profilepick import NEED, sound_of
from .qprofiles import floor
from .servers import Contents, File, Servers, Shown
from .state import utcnow

log = logging.getLogger(__name__)

OK, HIDDEN, LANGUAGE, DOUBT, RES, FOREIGN, DOUBLE = "ok", "unsichtbar", "sprache", "zweifel", "aufloesung", "fremd", "doppelt"
RESULTS = {HIDDEN: ("nicht zu sehen", "bad"), LANGUAGE: ("Sprache fehlt", "bad"), DOUBT: ("Sprache unklar", "warn"),
           RES: ("Auflösung zu niedrig", "warn"), FOREIGN: ("nur auf dem Medienserver", "off"), DOUBLE: ("doppelt", "warn"), OK: ("passt", "ok")}
OPTIONS = {"rescan": True, "language": True, "better": False, "adopt": False, "max": 3}

EVERY = timedelta(hours=24)
AFTER_IMPORT = timedelta(minutes=3)
AGAIN = timedelta(minutes=10)  # after a rescan, or while audio tracks are still being asked
FOLDERS = 20  # more at once: read the whole library
RESCANS = 3  # then the folder is wrong, not the scan
RETRY = [timedelta(days=d) for d in (1, 3, 7, 14, 30)]  # between two searches for the same title
SWAP_START = timedelta(minutes=30)  # a grabbed release must be in the queue by then
SWAP_IMPORT = timedelta(minutes=20)  # after our own import: the new file must be there
ADOPT = 20  # titles per round
EPISODES = 10  # per search

SCHEMA = """
CREATE TABLE IF NOT EXISTS compare_rows (key TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS compare_state (key TEXT NOT NULL, code TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, last TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '', fine INTEGER NOT NULL DEFAULT 0, bad TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (key, code));
CREATE TABLE IF NOT EXISTS compare_swaps (key TEXT PRIMARY KEY, data TEXT NOT NULL);
"""


@dataclass
class Row:
    key: str  # movie:<tmdb> | series:<tvdb>
    kind: str
    ext: int
    arr_id: int | None
    title: str
    year: int | None
    code: str
    want: str = ""
    arr: str = ""
    shown: str = ""
    detail: str = ""
    size: int = 0
    copies: int = 0  # files too many on the server
    bad: dict[str, list[int]] = field(default_factory=dict)  # series: result -> ids of the episodes
    path: str = ""  # only on the server: where

    @property
    def name(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


@dataclass
class Swap:
    key: str
    kind: str
    arr_id: int
    title: str
    release: str
    old: list[int]  # ids of the files to be replaced
    episodes: list[int]
    at: str
    download: str = ""
    imported: str = ""  # when we told Radarr/Sonarr to import it


@dataclass
class Want:
    langs: list[str]
    res: int  # at least this
    top: int  # never above
    text: str
    low: int = 0  # this is taken as well while there is nothing better


def want_of(profile: dict) -> Want:
    sound = sound_of(profile)
    langs = NEED.get(sound, [])
    allowed: list[tuple[int | None, int]] = []

    def walk(items: list[dict], group: int | None, ok: bool) -> None:
        for i in items:
            on = ok or bool(i.get("allowed"))
            if i.get("items"):
                walk(i["items"], i.get("id"), on)
            elif on:
                q = i.get("quality") or {}
                allowed.append((q.get("id"), int(q.get("resolution") or 0)))
                if group is not None:
                    allowed.append((group, int(q.get("resolution") or 0)))

    walk(profile.get("items") or [], None, False)
    sizes = [r for _, r in allowed if r]
    res = min(sizes, default=0)
    if profile.get("upgradeAllowed", True) and profile.get("cutoff") is not None:
        res = min((r for i, r in allowed if i == profile["cutoff"] and r), default=res)
    text = ", ".join(x for x in ({2160: "4K"}.get(res, f"{res}p") if res else "", german.langs_de(langs) if langs else "") if x)
    return Want(langs, res, max(sizes, default=0), text or "egal", floor(profile) or min(sizes, default=0))


def file_res(f: dict | None) -> int:
    return int((((f or {}).get("quality") or {}).get("quality") or {}).get("resolution") or 0)


def language(want: Want, f: dict, shown: list[str] | None) -> str:
    """OK, LANGUAGE (sure) or DOUBT (somebody says the wanted language is there)."""
    if not want.langs or ("German" in want.langs and len(want.langs) == 1 and german.confirmed.owns(f)):
        return OK
    named, real = german._langs(f), german.audio_langs(f)
    has = lambda langs: langs is not None and all(x in langs for x in want.langs)  # noqa: E731
    if shown is not None:
        return OK if has(shown) else DOUBT if has(real) or has(named) else LANGUAGE
    if real is not None:
        return OK if has(real) else DOUBT if has(named) else LANGUAGE
    return OK if not named or has(named) else LANGUAGE


def show(files: list[File]) -> tuple[int, list[str] | None]:
    """The best version of a title on the server."""
    if not files:
        return 0, None
    best = max(files, key=lambda f: ("German" in (f.langs or []), f.res))
    return best.res, best.langs


def describe(res: int, langs: list[str] | None) -> str:
    return ", ".join(x for x in ({0: "", 2160: "4K"}.get(res, f"{res}p"), german.langs_de(langs) if langs else "Ton unbekannt") if x)


class Compare:
    def __init__(self, db: Database, servers: Servers, radarr: Any, sonarr: Any, may_list: Callable[[Any, str], Any]):
        self.db, self.servers, self.radarr, self.sonarr, self.may_list = db, servers, radarr, sonarr, may_list
        self.running = False
        self.due: datetime | None = None
        self.event: Callable[[str, str], None] = db.event
        self.problem: Callable[[str, str], None] = lambda key, text: None
        self.changed: Callable[[], None] = lambda: None
        self.read: Callable[[Row], Any] | None = None  # one folder instead of the whole library, False: does not know where
        self.learn: Callable[[Contents, list[dict], list[dict]], None] = lambda there, movies, series: None
        db.script(SCHEMA)

    # ---- settings and results ------------------------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return bool(self.servers.names) and bool(self.radarr or self.sonarr)

    @property
    def options(self) -> dict:
        return {**OPTIONS, **self.db.get("compare_options", {})}

    @options.setter
    def options(self, value: dict) -> None:
        self.db.set("compare_options", {k: value[k] for k in OPTIONS if k in value})

    @property
    def last(self) -> dict:
        """{at, error, counts, pending}"""
        return self.db.get("compare_last", {})

    def rows(self) -> list[Row]:
        return [Row(**json.loads(r["data"])) for r in self.db.all("SELECT data FROM compare_rows")]

    def row(self, key: str) -> Row | None:
        r = self.db.one("SELECT data FROM compare_rows WHERE key=?", (key,))
        return Row(**json.loads(r["data"])) if r else None

    def state(self, key: str, code: str) -> dict:
        r = self.db.one("SELECT * FROM compare_state WHERE key=? AND code=?", (key, code))
        return dict(r) if r else {"key": key, "code": code, "tries": 0, "last": "", "note": "", "fine": 0, "bad": "[]"}

    def _save(self, s: dict, **change: Any) -> None:
        s.update(change)
        self.db.run("INSERT OR REPLACE INTO compare_state(key, code, tries, last, note, fine, bad) VALUES (?,?,?,?,?,?,?)",
                    [s[k] for k in ("key", "code", "tries", "last", "note", "fine", "bad")])

    def leave(self, key: str, code: str, fine: bool = True) -> None:
        """"So lassen": this result is fine for this title."""
        self._save(self.state(key, code), fine=int(fine))

    def swaps(self) -> dict[str, Swap]:
        return {r["key"]: Swap(**json.loads(r["data"])) for r in self.db.all("SELECT * FROM compare_swaps")}

    def _keep(self, s: Swap) -> None:
        self.db.run("INSERT OR REPLACE INTO compare_swaps VALUES (?,?)", (s.key, json.dumps(asdict(s), ensure_ascii=False)))

    def soon(self, wait: timedelta = AFTER_IMPORT) -> None:
        at = utcnow() + wait
        self.due = min(self.due, at) if self.due else at

    # ---- when ----------------------------------------------------------------------------------------------------
    async def tick(self) -> None:
        """Every minute."""
        if self.running or not self.ready:
            return
        if self.db.one("SELECT 1 FROM compare_swaps LIMIT 1"):
            await self.follow()
        at = self.last.get("at")
        if (self.due and self.due <= utcnow()) or not at or datetime.fromisoformat(at) + EVERY <= utcnow():
            await self.run()

    async def run(self) -> str:
        """Compare everything, then do what may happen by itself. "" or what went wrong."""
        if self.running or not self.ready:
            return "" if self.running else "Dafür müssen Plex oder Jellyfin und Radarr oder Sonarr verbunden sein."
        self.running, self.due = True, None
        error = ""
        try:
            rows, pending = await self.look()
            with self.db._lock, self.db._db:
                self.db._db.execute("DELETE FROM compare_rows")
                self.db._db.executemany("INSERT INTO compare_rows VALUES (?,?)",
                                        [(r.key, json.dumps(asdict(r), ensure_ascii=False)) for r in rows])
            self._forget({(r.key, r.code) for r in rows})
            counts: dict[str, int] = {}
            for r in rows:
                counts[r.code] = counts.get(r.code, 0) + 1
            self.db.set("compare_last", {"at": utcnow().isoformat(), "error": "", "counts": counts, "pending": pending})
            if pending:
                self.soon(AGAIN)
            await self.react(rows)
        except (ArrError, PlexError) as e:
            error = str(e)
            log.warning("Abgleich: %s", e)
            self.db.set("compare_last", {**self.last, "at": utcnow().isoformat(), "error": error})
            self.soon(timedelta(hours=1))
        finally:
            self.running = False
            self.changed()
        return error

    def _forget(self, now: set[tuple[str, str]]) -> None:
        """Solved ones start from zero if they come back; "so lassen" stays."""
        for r in self.db.all("SELECT key, code, fine FROM compare_state"):
            if not r["fine"] and (r["key"], r["code"]) not in now:
                self.db.run("DELETE FROM compare_state WHERE key=? AND code=?", (r["key"], r["code"]))

    # ---- looking -------------------------------------------------------------------------------------------------
    async def look(self) -> tuple[list[Row], int]:
        movies = await self.radarr.library() if self.radarr else []
        series = await self.sonarr.library() if self.sonarr else []
        there = await self.servers.contents()
        if not there.titles and (any(m.get("hasFile") for m in movies) or any((s.get("statistics") or {}).get("episodeFileCount") for s in series)):
            raise PlexError(f"{' und '.join(self.servers.names)} zeigt keinen einzigen Titel. Ist die Bibliothek gerade nicht erreichbar?")
        self.learn(there, movies, series)
        rows: list[Row] = []
        if self.radarr:
            wants = {p["id"]: want_of(p) for p in await self.radarr.quality_profiles()}
            rows += [r for m in movies if (r := self._movie(m, wants, there))]
        if self.sonarr:
            wants = {p["id"]: want_of(p) for p in await self.sonarr.quality_profiles()}
            sem = asyncio.Semaphore(4)

            async def one(s: dict) -> Row | None:
                async with sem:
                    return self._series(s, await self.sonarr.episodes(s["id"]), wants, there)

            rows += [r for r in await asyncio.gather(*(one(s) for s in series if (s.get("statistics") or {}).get("episodeFileCount"))) if r]
        known = {("movie", m.get("tmdbId")) for m in movies} | {("series", s.get("tvdbId")) for s in series}
        for key, t in there.titles.items():
            if key not in known and (self.radarr if t.kind == "movie" else self.sonarr) is not None:
                rows.append(self._foreign(t))
        return rows, there.pending

    def _movie(self, m: dict, wants: dict[int, Want], there: Contents) -> Row | None:
        f = m.get("movieFile") if m.get("hasFile") else None
        if not f:
            return None
        want = wants.get(m.get("qualityProfileId") or 0) or Want([], 0, 0, "egal")
        seen = there.titles.get(("movie", m.get("tmdbId") or 0))
        r = Row(f"movie:{m.get('tmdbId')}", "movie", m.get("tmdbId") or 0, m["id"], m.get("title") or "?", m.get("year"), OK, want.text,
                describe(file_res(f), german.file_langs(f)), size=int(m.get("sizeOnDisk") or 0))
        if seen is None:
            r.code, r.shown = HIDDEN, "nichts"
            return r
        res, langs = show(seen.files)
        r.shown, r.copies = describe(res, langs), max(0, len(seen.files) - len(seen.on))
        lang = language(want, f, langs)
        low = min(x for x in (file_res(f) or 9999, res or 9999))
        r.code = lang if lang != OK else RES if low < want.res else DOUBLE if r.copies else OK
        return r

    def _series(self, s: dict, episodes: list[dict], wants: dict[int, Want], there: Contents) -> Row:
        want = wants.get(s.get("qualityProfileId") or 0) or Want([], 0, 0, "egal")
        seen = there.titles.get(("series", s.get("tvdbId") or 0))
        have = [e for e in episodes if e.get("hasFile")]
        r = Row(f"series:{s.get('tvdbId')}", "series", s.get("tvdbId") or 0, s["id"], s.get("title") or "?", s.get("year"), OK, want.text,
                size=int((s.get("statistics") or {}).get("sizeOnDisk") or 0))
        arr: list[str] = []
        srv: list[str] = []
        names: dict[str, list[str]] = {}
        for e in have:
            f = e.get("episodeFile") or {}
            arr.append(describe(file_res(f), german.file_langs(f)) if f else "")
            files = seen.episodes.get((e["seasonNumber"], e["episodeNumber"])) if seen else None
            if not files:
                code = HIDDEN
            else:
                res, langs = show(files)
                srv.append(describe(res, langs))
                if seen and len(files) > len(seen.on):
                    r.copies += len(files) - len(seen.on)
                code = language(want, f, langs) if f else OK
                if code == OK and f and min(file_res(f) or 9999, res or 9999) < want.res:
                    code = RES
            if code != OK:
                r.bad.setdefault(code, []).append(e["id"])
                names.setdefault(code, []).append(f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}")
        most = lambda xs: max(set(xs), key=xs.count) if (xs := [x for x in xs if x]) else ""  # noqa: E731
        r.arr = f"{len(have)} Folgen" + (f", meist {most(arr)}" if most(arr) else "")
        r.shown = f"{len(srv)} Folgen" + (f", meist {most(srv)}" if most(srv) else "") if srv else "nichts"
        r.code = next((c for c in (HIDDEN, LANGUAGE, DOUBT, RES) if c in r.bad), DOUBLE if r.copies else OK)
        if r.code in names:
            n = names[r.code]
            r.detail = ("alle Folgen" if len(n) == len(have) and len(n) > 1 else ", ".join(n[:4]) + (f" und {len(n) - 4} weitere" if len(n) > 4 else ""))
        return r

    @staticmethod
    def _foreign(t: Shown) -> Row:
        files = t.files or [f for fs in t.episodes.values() for f in fs]
        res, langs = show(files)
        text = (f"{len(t.episodes)} Folgen, " if t.kind == "series" else "") + describe(res, langs)
        return Row(f"{t.kind}:{t.ext}", t.kind, t.ext, None, t.title, t.year, FOREIGN, "", "nicht bekannt", text,
                   path=next((f.path for f in files if f.path), ""))

    # ---- what happens by itself --------------------------------------------------------------------------------------
    def used(self) -> int:
        """Searches started here today."""
        return int(self.db.get(f"compare_used:{utcnow().date()}", 0))

    def _count(self) -> None:
        n = self.used() + 1
        self.db.run("DELETE FROM kv WHERE key LIKE 'compare_used:%'")
        self.db.set(f"compare_used:{utcnow().date()}", n)

    async def react(self, rows: list[Row]) -> None:
        opt, busy = self.options, self.swaps()
        open_ = [(r, s) for r in rows if r.code != OK and not (s := self.state(r.key, r.code))["fine"]]
        hidden = [(r, s) for r, s in open_ if r.code == HIDDEN and s["tries"] < RESCANS]
        if opt["rescan"] and hidden:
            await self.rescan(hidden)
        waiting = [(r, s) for r, s in open_ if (r.code == LANGUAGE and opt["language"] or r.code == RES and opt["better"])
                   and r.key not in busy and self._ready_again(s)]
        for r, _ in sorted(waiting, key=lambda x: (x[1]["tries"], x[0].code != LANGUAGE, x[1]["last"])):
            if self.used() >= int(opt["max"]):
                break
            try:
                await self.search(r)
            except ArrError as e:
                log.info("Abgleich, Suche für %s: %s", r.title, e)
        if opt["adopt"]:
            for r, s in [x for x in open_ if x[0].code == FOREIGN and not x[1]["tries"]][:ADOPT]:
                try:
                    await self.adopt(r)
                except ArrError as e:
                    self._save(s, tries=s["tries"] + 1, note=str(e), last=utcnow().isoformat())

    @staticmethod
    def _ready_again(s: dict) -> bool:
        if not s["tries"] or not s["last"]:
            return True
        return datetime.fromisoformat(s["last"]) + RETRY[min(s["tries"], len(RETRY)) - 1] <= utcnow()

    async def rescan(self, rows: list[tuple[Row, dict]]) -> None:
        """Only the folders; the whole library if that is not possible, for the last try or for very many."""
        whole = len(rows) > FOLDERS or self.read is None
        for r, s in rows:
            try:
                whole = whole or s["tries"] + 1 >= RESCANS or not await self.read(r)
            except ArrError as e:
                log.info("Ordner von %s: %s", r.title, e)
        if whole:
            await self.servers.refresh()
        for r, s in rows:
            n = s["tries"] + 1
            self._save(s, tries=n, last=utcnow().isoformat(), note=f"{'Die Bibliothek' if whole else 'Der Ordner'} wird neu eingelesen." if n < RESCANS else
                       "Auch nach dem Einlesen nicht zu sehen. Kennt der Medienserver diesen Ordner?")
        self.soon(AGAIN)

    async def search(self, r: Row, by_hand: bool = False) -> str:
        """Look for a better file. The old one stays until the new one is there. Returns what happened."""
        svc, kind = (self.radarr, "movie") if r.kind == "movie" else (self.sonarr, "series")
        if svc is None or r.arr_id is None or r.code not in (LANGUAGE, DOUBT, RES):
            raise ArrError("Hier gibt es nichts zu suchen.")
        if r.key in self.swaps():
            return "Eine neue Version lädt schon."
        if not await self.may_list(svc, kind):
            if by_hand:
                raise ArrError("Die Suchanfragen für heute sind aufgebraucht. Morgen geht es weiter.")
            return ""
        s = self.state(r.key, r.code)
        self._count()
        if r.code == RES:  # Radarr and Sonarr do this themselves, and only replace what is really better
            if r.kind == "movie":
                await svc.search(r.arr_id)
            else:
                await svc.search_episodes(r.bad[RES][:EPISODES])
            text = "Radarr sucht eine bessere Version." if r.kind == "movie" else "Sonarr sucht bessere Versionen."
        else:
            text = await self._other_language(svc, r, json.loads(s["bad"]))
        self._save(s, tries=s["tries"] + 1, last=utcnow().isoformat(), note=text)
        self.event(f"{'radarr' if r.kind == 'movie' else 'sonarr'}:{r.arr_id}", f"Abgleich: {text}")
        return text

    async def _other_language(self, svc: Any, r: Row, bad: list[str]) -> str:
        item = await svc.get(r.arr_id)
        want = want_of(next((p for p in await svc.quality_profiles() if p["id"] == item.get("qualityProfileId")), {}))
        if r.kind == "movie":
            f = item.get("movieFile") or {}
            files, episodes = [f], []
            rels = await svc.releases(movieId=r.arr_id)
        else:
            eps = await svc.episodes(r.arr_id)
            ids = r.bad.get(r.code) or []
            first = next((e for e in eps if e["id"] in ids and e.get("episodeFile")), None)
            if first is None:
                return "Die Folge ist inzwischen ersetzt."
            files, episodes = [first["episodeFile"]], [first["id"]]
            rels = await svc.releases(episodeId=first["id"])
        old = {(f.get("sceneName") or "").lower() for f in files} | {b.lower() for b in bad}
        fits = [x for x in rels if usable(x, want, r.kind, old - {""}, file_res(files[0]))]
        if not fits:
            return f"{len(rels)} Versionen gefunden, keine auf {german.langs_de(want.langs)}." if rels else "Nichts gefunden."
        best = max(fits, key=lambda x: (file_res(x) >= want.res, manage._score(x)))
        await svc.grab(best)
        self._keep(Swap(r.key, r.kind, r.arr_id or 0, r.title, best.get("title") or "?", [f["id"] for f in files if f.get("id")], episodes,
                        utcnow().isoformat()))
        return f"Lädt eine Version auf {german.langs_de(want.langs)}. Die alte Datei bleibt, bis sie da ist."

    # ---- replacing ---------------------------------------------------------------------------------------------------
    async def follow(self) -> None:
        for name, svc in (("movie", self.radarr), ("series", self.sonarr)):
            mine = [s for s in self.swaps().values() if s.kind == name]
            if not mine or svc is None:
                continue
            try:
                queue = await svc.queue()
                for s in mine:
                    await self._follow(svc, s, queue)
            except ArrError as e:
                log.info("Abgleich, laufende Ersetzungen: %s", e)

    async def _follow(self, svc: Any, s: Swap, queue: list[dict]) -> None:
        def mine(q: dict) -> bool:
            if s.download:
                return q.get("downloadId") == s.download
            return q.get("title") == s.release and (q.get("movieId") == s.arr_id if s.kind == "movie" else q.get("seriesId") == s.arr_id)

        recs = [q for q in queue if mine(q)]
        now = utcnow()
        if recs and not s.download and recs[0].get("downloadId"):
            s.download = recs[0]["downloadId"]
            self._keep(s)
        if recs and not stuck(recs[0]):
            return
        if recs:
            why = " ".join(reasons(recs)).lower()
            if any(x in why for x in BROKEN):
                await drop(svc, recs)
                return self._failed(s, "Der Download war defekt.")
            if not s.imported:  # Radarr: "not an upgrade" – we know better
                s.imported = now.isoformat()
                self._keep(s)
                if not await Autopilot.manual_import(svc, s.download, recs):
                    self._failed(s, "Der Download ließ sich nicht übernehmen.")
                return
            if now - datetime.fromisoformat(s.imported) > SWAP_IMPORT:
                self.problem(f"swap:{s.key}", f"{s.title}: Die neue Version ist geladen, {svc.kind} übernimmt sie aber nicht. "
                                              + "; ".join(reasons(recs))[:200])
                self._failed(s, "Geladen, ließ sich aber nicht übernehmen.")
            return
        if await self._replaced(svc, s):
            self.db.run("DELETE FROM compare_swaps WHERE key=?", (s.key,))
            self.db.run("DELETE FROM compare_state WHERE key=? AND fine=0", (s.key,))  # the next episode does not have to wait
            self.event(f"{'radarr' if s.kind == 'movie' else 'sonarr'}:{s.arr_id}", "Abgleich: Die neue Version ist da, die alte ist ersetzt.")
            self.soon()
        elif s.download and not s.imported or now - datetime.fromisoformat(s.imported or s.at) > SWAP_START:
            if s.download and not s.imported:  # just left the queue: give Radarr a moment to note the import
                s.imported = now.isoformat()
                self._keep(s)
                return
            self._failed(s, "Der Download ist fehlgeschlagen.")

    async def _replaced(self, svc: Any, s: Swap) -> bool:
        if s.kind == "movie":
            f = (await svc.get(s.arr_id)).get("movieFile") or {}
            return bool(f.get("id")) and f["id"] not in s.old
        eps = [e for e in await svc.episodes(s.arr_id) if e["id"] in s.episodes]
        return bool(eps) and all(e.get("hasFile") and e.get("episodeFileId") not in s.old for e in eps)

    def _failed(self, s: Swap, text: str) -> None:
        self.db.run("DELETE FROM compare_swaps WHERE key=?", (s.key,))
        for code in (LANGUAGE, DOUBT):
            st = self.state(s.key, code)
            if st["tries"]:
                self._save(st, note=f"{text} Die alte Datei ist noch da.", bad=json.dumps([*json.loads(st["bad"]), s.release][-20:]))
        self.event(f"{'radarr' if s.kind == 'movie' else 'sonarr'}:{s.arr_id}", f"Abgleich: {text} Die alte Datei ist noch da.")

    # ---- only on the server --------------------------------------------------------------------------------------------
    async def adopt(self, r: Row) -> str:
        """Add it to Radarr/Sonarr with the folder it already lies in. ArrError if they do not see that folder."""
        svc = self.radarr if r.kind == "movie" else self.sonarr
        if svc is None or r.code != FOREIGN:
            raise ArrError("Das geht hier nicht.")
        parts = [p for p in r.path.replace("\\", "/").split("/")[:-1] if p]
        folder = next(((root["path"], u["path"]) for root in await svc.root_folders() for u in root.get("unmappedFolders") or []
                       if (u.get("name") or "") in parts[-2:]), None)
        if folder is None:
            raise ArrError(f"{svc.kind} sieht den Ordner „{parts[-1] if parts else '?'}“ nicht in seinem Hauptordner. Bitte dort von Hand importieren.")
        prof = await svc.resolve_profile(None)
        item = await (svc.lookup_tmdb(r.ext) if r.kind == "movie" else svc.lookup_tvdb(r.ext))
        if item.get("id"):
            return "Steht schon in der Bibliothek."
        item.update(qualityProfileId=prof["id"], rootFolderPath=folder[0], path=folder[1], monitored=True)
        if r.kind == "movie":
            item["addOptions"] = {"searchForMovie": False}
            item.setdefault("minimumAvailability", "released")
        else:
            item.update(seasonFolder=True, addOptions={"monitor": "existing", "searchForMissingEpisodes": False})
            if (lang := await svc._language_profile_id()) is not None:
                item["languageProfileId"] = lang
        await svc._req("POST", svc._item_path, json=item)
        self._save(self.state(r.key, FOREIGN), tries=1, last=utcnow().isoformat(), note=f"In {svc.kind} übernommen.")
        self.soon()
        return f"In {svc.kind} übernommen."


def usable(r: dict, want: Want, kind: str, old: set[str], now_res: int) -> bool:
    """A release in the wanted languages, not above the profile, not worse than what is there."""
    if not r.get("guid") or r.get("indexerId") is None or (r.get("title") or "").lower() in old:
        return False
    if any(b in " ".join(r.get("rejections") or []).lower() for b in manage.BAD_REJECTIONS):
        return False
    res = file_res(r)
    if want.top and res > want.top or res < min(now_res, want.res):
        return False
    limits = MAX_GB["movie" if kind == "movie" else "episode"]
    if (r.get("size") or 0) > limits.get(res, limits[0]) * 2**30 and not r.get("fullSeason"):
        return False
    langs = german._langs(r)
    return all(german._is_german_release(r) if x == "German" else x in langs or (x == "English" and "German" in want.langs and ".dl." in
               (r.get("title") or "").lower()) for x in want.langs)


