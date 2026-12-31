"""Tidying up: the four lists, what is protected, duplicates of both servers, rules said as a sentence."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from ..sources.arr import ArrError
from ..sources.plex import PlexError
from . import books, dupes
from .cleanup import Rule
from .mediamgr import PROTECT_DAYS
from .media import Report, Title
from .servers import Servers

log = logging.getLogger(__name__)

SEEN, STALE, NEVER, DOUBLE = "gesehen", "lange", "nie", "doppelt"
LISTS = {SEEN: "Von allen gesehen", STALE: "Lange nicht angeschaut", NEVER: "Nie angeschaut", DOUBLE: "Doppelt"}


def lock(t: Title, kept: set[tuple[str, int]], requests: dict[tuple[str, int], set[int]], name_of: Callable[[int], str], uid: int | None,
         now: datetime) -> str:
    """Why this title must not be deleted ("" = it may). uid: who wants to delete, None: a rule."""
    if (t.service, t.arr_id) in kept:
        return "Immer behalten"
    since = now - timedelta(days=PROTECT_DAYS)
    watcher = next((u for u, seen in t.viewed_by.items() if u in t.started_by and u not in t.complete_by and seen > since), None)
    if watcher is not None:
        return f"{name_of(watcher)} schaut gerade"
    if asker := next((u for u in requests.get((t.kind, t.ext_id or 0), ()) if u != uid), None):
        return f"Vor Kurzem gewünscht von {name_of(asker)}"
    return ""


def pick(report: Report, what: str, days: int) -> list[Title]:
    if what == SEEN:
        return report.section("watched")
    if what == NEVER:
        return report.section("unwatched", days)
    return sorted(report.section("stale", days), key=lambda t: t.last_viewed or report.made)


# ---- duplicates -----------------------------------------------------------------------------------------------------
@dataclass
class Scan:
    """What is there more than once, before any wish is applied: changing the wish does not ask the server again."""

    server: str = ""
    metas: list[dict] = field(default_factory=list)
    pending: int = 0  # audio tracks still to be asked
    known: dict[str, tuple[str, str, int]] = field(default_factory=dict)  # file name -> (Radarr | Sonarr, path inside the title's folder, size)
    near: list[str] = field(default_factory=list)  # Jellyfin: every file in the folders of these titles
    books: list[dict] = field(default_factory=list)  # for dupes.collect_books

    def without(self, keys: set[str]) -> None:
        """These versions were just deleted."""
        gone = {str((p[0].get("file") if (p := x.get("Part") or [{}]) else "") or "") for m in self.metas for x in m.get("Media") or []
                if f"{m.get('ratingKey')}:{x.get('id')}" in keys}
        for m in self.metas:
            m["Media"] = [x for x in m.get("Media") or [] if f"{m.get('ratingKey')}:{x.get('id')}" not in keys]
        self.near = [f for f in self.near if f not in gone]
        for b in self.books:
            b["files"] = [f for f in b["files"] if f"buch{b['id']}:{f['id']}" not in keys]


def folder(path: str) -> str:
    return re.split(r"[\\/][^\\/]*$", path)[0]


def slashes(path: str) -> str:
    return path.replace("\\", "/")


def doubles(scan: Scan, prefs: dict) -> list[dupes.Group]:
    out = dupes.collect(scan.metas, prefs)
    folders: dict[str, set[str]] = {}
    if scan.server == "Jellyfin":
        for m in scan.metas:
            for x in m.get("Media") or []:
                for p in x.get("Part") or []:
                    folders.setdefault(folder(slashes(p.get("file") or "")), set()).add(p.get("file") or "")
        for f in scan.near:
            folders.setdefault(folder(slashes(f)), set()).add(f)
    for g in out:
        for v in g.versions:
            path = slashes(v.file)
            hit = scan.known.get(path.rsplit("/", 1)[-1].lower())
            if hit and hit[2] in (0, v.size):
                v.arr, rel, _ = hit
                v.home = path[: -len(rel)].rstrip("/") if path.lower().endswith("/" + rel.lower()) else folder(path)
            if scan.server == "Jellyfin" and not v.locked:
                # Jellyfin deletes the whole folder of a film. That must never take a good file along.
                a = folder(path)
                if g.kind != "movie":
                    v.locked = "Einzelne Folgen löscht Jellyfin nicht sicher, bitte von Hand"
                elif not a or any(files - {v.file} for f, files in folders.items() if f == a or f.startswith(a + "/")):
                    v.locked = "Im selben Ordner liegt noch mehr, Jellyfin würde alles löschen"
        if any(v.locked for v in g.versions):
            dupes.plan(g, prefs)
    return out + dupes.collect_books(scan.books, prefs)


KEEP = ("type", "ratingKey", "title", "year", "Guid", "duration", "parentIndex", "index", "grandparentTitle", "grandparentRatingKey", "_show", "_library")
KEEP_MEDIA = ("id", "videoResolution", "duration", "bitrate", "videoCodec")


def paths(m: dict) -> list[str]:
    return [p["file"] for x in m.get("Media") or [] for p in x.get("Part") or [] if p.get("file")]


def only_doubles(metas: list[dict]) -> tuple[list[dict], list[str]]:
    """(titles that matter for duplicates, every file in their folders): thousands of others need not be looked at with every click."""
    twice = [m for g in dupes.groups(metas) for m in g]
    ids, files, names = {id(m) for m in twice}, {f for m in twice for f in paths(m)}, {dupes._name_key(m) for m in twice if m.get("type") != "episode"} - {None}
    # a file that is in two titles, a title recognised only by its name: the others decide with
    keep = [m for m in metas if id(m) in ids or not files.isdisjoint(paths(m)) or m.get("type") != "episode" and dupes._name_key(m) in names]
    homes, near = {folder(slashes(f)) for f in files}, []
    for f in (f for m in metas for f in paths(m)):
        at = folder(slashes(f))
        while at and at not in homes and "/" in at:
            at = at.rsplit("/", 1)[0]
        if at in homes:
            near.append(f)
    slim = [{**{k: m[k] for k in KEEP if k in m}, "Media": [
        {**{k: x[k] for k in KEEP_MEDIA if k in x}, "Part": [{k: p[k] for k in ("file", "size", "Stream") if k in p} for p in x.get("Part") or []]}
        for x in m.get("Media") or []]} for m in keep]
    return slim, near


async def scan(servers: Servers, radarr: Any, sonarr: Any, chaptarr: Any = None, step: Callable[..., None] = lambda *a: None) -> Scan:
    step("Plex oder Jellyfin wird gelesen")
    server, metas, pending = await servers.versions(step)
    metas, near = only_doubles(metas)
    out = Scan(server, metas, pending, near=near if server == "Jellyfin" else [])
    files = {slashes(f).rsplit("/", 1)[-1].lower() for m in metas for f in paths(m)}

    def know(name: str, f: dict) -> None:
        rel = slashes(f.get("relativePath") or "")
        if rel and (last := rel.rsplit("/", 1)[-1].lower()) in files:
            out.known[last] = (name, rel, int(f.get("size") or 0))

    async def from_radarr() -> None:
        for m in await radarr.library():
            know("Radarr", m.get("movieFile") or {})

    async def from_sonarr() -> None:
        shows = {g.tvdb for g in dupes.collect(metas, dupes.DEFAULT_PREFS) if g.tvdb}
        mine = [s for s in await sonarr.library() if s.get("tvdbId") in shows] if shows else []
        await each(mine, lambda s: sonarr.episode_files(s["id"]), lambda s, got: [know("Sonarr", f) for f in got],
                   lambda n: step("Sonarr wird gefragt, was es verwaltet", n, len(mine)))

    async def from_chaptarr() -> None:
        shelf = [b for b in await chaptarr.library() if b.get("id") and books.has_file(b)]
        got: list[dict] = []
        await each(shelf, lambda b: chaptarr.files(b["id"]), lambda b, files: got.append(
            {"id": b["id"], "title": b.get("title") or "?", "author": (b.get("author") or {}).get("authorName") or b.get("authorTitle") or "",
             "files": [{"id": f["id"], "path": f.get("path") or "", "size": f.get("size") or 0} for f in files if f.get("id")]}),
            lambda n: step("Bücher werden verglichen", n, len(shelf)))
        twice = {v.rating_key for g in dupes.collect_books(got, dupes.DEFAULT_PREFS) for v in g.versions}
        out.books = [b for b in got if f"buch{b['id']}" in twice]

    if server and radarr or server and sonarr:
        step("Radarr und Sonarr werden gefragt, was sie verwalten")
    for on, look in ((server and radarr, from_radarr), (server and sonarr, from_sonarr), (chaptarr, from_chaptarr)):
        if on:
            try:
                await look()
            except ArrError as e:
                log.info("Doppeltes, %s: %s", look.__name__, e)
    return out


async def each(items: list, ask: Callable[[Any], Any], take: Callable[[Any, Any], Any], step: Callable[[int], None]) -> None:
    """One request per item, a few at the same time."""
    sem, done = asyncio.Semaphore(6), 0

    async def one(x: Any) -> None:
        nonlocal done
        async with sem:
            take(x, await ask(x))
        done += 1
        step(done)

    await asyncio.gather(*(one(x) for x in items))


def to_json(s: Scan) -> dict:
    return asdict(s)


def from_json(raw: dict | None) -> Scan | None:
    try:
        return Scan(**raw) if raw else None
    except TypeError:  # from another version
        return None


def loses(g: dupes.Group, gone: set[str]) -> str:
    """Radarr/Sonarr lose their file and do not see the one that stays: they would load it again."""
    v = next((v for v in g.versions if v.key in gone and v.arr), None)
    if v is None or any(slashes(x.file).startswith(v.home + "/") for x in g.versions if x.key not in gone):
        return ""
    return v.arr


async def delete_copies(servers: Servers, radarr: Any, sonarr: Any, items: list[tuple[dupes.Group, set[str]]],
                        step: Callable[[], None] = lambda: None, chaptarr: Any = None, deleted: set[str] | None = None) -> list[str]:
    """Returns what did not work; deleted: collects what is gone. Radarr/Sonarr look at the folders again afterwards."""
    failed: list[str] = []
    deleted = set() if deleted is None else deleted
    done: list[tuple[dupes.Group, set[str]]] = []
    for g, keys in items:
        gone = set()
        for v in g.versions:
            if v.key not in keys:
                continue
            try:
                if v.locked:
                    raise PlexError(v.locked)
                if g.kind == "book":
                    if chaptarr is None:
                        raise PlexError("Chaptarr ist nicht mehr verbunden.")
                    await chaptarr.delete_file(int(v.media_id))
                elif servers.plex_owner():
                    await servers.plex.delete_media(servers.plex_owner(), v.rating_key, v.media_id)
                elif servers.jelly is not None:
                    await servers.jelly.delete(str(v.media_id))
                else:
                    raise PlexError("Plex ist nicht mehr verbunden.")
                gone.add(v.key)
                deleted.add(v.key)
            except (PlexError, ArrError) as e:
                failed.append(f"{g.name}: {e}")
            step()
        if gone and g.kind == "book":  # an entry without any file left would be loaded again
            for entry in {v.rating_key for v in g.versions if v.key in gone} - {v.rating_key for v in g.versions if v.key not in gone}:
                try:
                    await chaptarr.unwant(int(entry.removeprefix("buch")))
                except ArrError as e:
                    failed.append(f"{g.name}: Chaptarr sucht das Buch noch ({e})")
        elif gone:
            done.append((g, gone))
    try:
        await _tell_arr(radarr, sonarr, done)
    except ArrError as e:
        log.info("Neu einlesen nach dem Aufräumen: %s", e)
        failed.append(f"Radarr oder Sonarr konnten nicht neu einlesen: {e}")
    return failed


async def _tell_arr(radarr: Any, sonarr: Any, done: list[tuple[dupes.Group, set[str]]]) -> None:
    films = {g.ext[1]: loses(g, gone) for g, gone in done if g.ext and g.kind == "movie"}
    if films and radarr:
        ids = []
        for m in await radarr.library():
            if m.get("tmdbId") in films:
                ids.append(m["id"])
                if films[m["tmdbId"]] and m.get("monitored"):
                    await radarr.set_monitored(m["id"], False)
        if ids:
            await radarr.command("RescanMovie", movieIds=ids)
    shows = [(g, loses(g, gone)) for g, gone in done if g.kind == "series"]
    if shows and sonarr:
        for s in await sonarr.library():
            mine = [(g, lost) for g, lost in shows if g.tvdb == s.get("tvdbId") or (g.tvdb is None and g.show.lower() == (s.get("title") or "").lower())]
            if not mine:
                continue
            if lost := {g.name.rsplit(" ", 1)[-1] for g, away in mine if away}:
                await sonarr.set_episodes_monitored([e["id"] for e in await sonarr.episodes(s["id"])
                                                     if f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}" in lost], False)
            await sonarr.command("RescanSeries", seriesId=s["id"])


# ---- "Filme, die alle gesehen haben, nach 60 Tagen löschen" -------------------------------------------------------------
UNITS = {"tag": 1, "woche": 7, "monat": 30, "jahr": 365}
WORDS = {"ein": 1, "zwei": 2, "drei": 3, "vier": 4, "fünf": 5, "sechs": 6, "sieben": 7, "acht": 8, "neun": 9, "zehn": 10, "zwölf": 12}


def rule_from(text: str, low_gb: int) -> dict | None:
    """A sentence → what RuleStore.add needs. None: not understood. low_gb: what "wenig Platz" means."""
    low = " ".join(text.lower().split())
    ask = bool(re.search(r"nicht (automatisch|von (allein|selbst))|(erst|vorher) fragen", low))
    low = re.sub(r"(aber )?nicht (automatisch|von (allein|selbst))", "", low)
    film, show = bool(re.search(r"\bfilme?\b", low)), bool(re.search(r"\bserien?\b", low))
    kind = "movie" if film and not show else "series" if show and not film else "all"
    days = None
    if re.search(r"halbe[nmsr]? jahr", low):
        days = 182
    elif m := re.search(r"(\d+|" + "|".join(WORDS) + r")(?:e[nmrs]?)? ?(tag|woche|monat|jahr)", low):
        days = (int(m[1]) if m[1].isdigit() else WORDS[m[1]]) * UNITS[m[2]]
    if "seit" in low and not re.search(r"\bnie(mals)?\b", low) and re.search(r"\b(nicht|niemand|keiner)\b", low):
        what = "stale"
    elif re.search(r"\b(nie|niemals|niemand|keiner|ungesehen\w*|noch nicht|nie(mand)? angeschaut)\b", low):
        what = "unwatched"
    elif re.search(r"\bnicht( mehr)?\b", low):
        what = "stale"
    elif re.search(r"gesehen|geschaut|angeschaut|geguckt", low):
        what = "watched"
    else:
        return None
    if not days or not 1 <= days <= 3650:
        return None
    space = None
    if m := re.search(r"unter (\d+) ?(gb|tb|gigabyte|terabyte)", low):
        space = int(m[1]) * (1024 if m[2].startswith("t") else 1)
    elif re.search(r"(platz|speicher)\w* .*(knapp|wenig|voll|eng)|(knapp|wenig)\w* .*(platz|speicher)", low):
        space = low_gb or 50
    auto = bool(re.search(r"automatisch|ohne (nach|zu )?frage|von (allein|selbst)", low)) and not ask
    return {"what": what, "kind": kind, "days": days, "low_space_gb": space, "auto": auto}


def rule_text(r: Rule) -> str:
    what = {"watched": "die alle gesehen haben", "unwatched": "die nie jemand angeschaut hat", "stale": "die lange niemand mehr angeschaut hat"}[r.what]
    kind = {"movie": "Filme", "series": "Serien", "all": "Filme und Serien"}[r.kind]
    since = "nach dem letzten Anschauen" if r.what != "unwatched" else "nach dem Laden"
    return f"{kind}, {what}, {r.days} Tage {since}" + (f", nur wenn weniger als {r.low_space_gb} GB frei sind" if r.low_space_gb else "")
