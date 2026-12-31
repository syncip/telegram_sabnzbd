"""After every import: is it really to be seen in Plex and Jellyfin? If not, tell the server which folder is new.

Only that folder is read, not the whole library (for servers that do not scan by themselves). Radarr/Sonarr often know the folder under
another path than the server (/movies and /data/media/Filme): the pairs are learned from titles both sides know (`learn`), else the
server's libraries are tried by name. Only when this did not help twice, the whole library is read once, then the admins are told."""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from ..sources import plex as px
from ..sources.arr import ArrError
from ..sources.plex import PlexError
from .db import Database
from .servers import Contents, Servers
from .state import utcnow

log = logging.getLogger(__name__)

FIRST = timedelta(minutes=1)  # the server may notice it by itself
WAITS = [timedelta(minutes=3), timedelta(minutes=10), timedelta(minutes=30)]  # after each try; Jellyfin waits a minute itself
FOLDER_TRIES = 2  # then the whole library once
RETRY_DOWN = timedelta(minutes=15)
GIVE_UP = timedelta(days=2)  # a server that is off for longer: the daily comparison finds the rest


@dataclass
class Waiting:
    key: str  # radarr:12 | sonarr:7
    title: str
    at: str
    next: str
    episodes: list[int] = field(default_factory=list)
    tries: int = 0


def parts(path: str) -> list[str]:
    return [x for x in re.split(r"[\\/]+", path) if x]


def base(path: str) -> str:
    return (parts(path) or [""])[-1].lower()


def join(root: str, rest: list[str]) -> str:
    sep = "\\" if "\\" in root and "/" not in root else "/"
    return root.rstrip("\\/") + "".join(sep + x for x in rest)


def under(path: str, root: str) -> list[str] | None:
    """The part of path below root, None if it is not there."""
    p, r = parts(path), parts(root)
    return p[len(r):] if r and [x.lower() for x in p[:len(r)]] == [x.lower() for x in r] else None


class Arrival:
    def __init__(self, db: Database, servers: Servers, radarr: Any, sonarr: Any, wanted: Callable[[], bool]):
        self.db, self.servers, self.radarr, self.sonarr, self.wanted = db, servers, radarr, sonarr, wanted
        self.event: Callable[[str, str], None] = db.event
        self.problem: Callable[[str, str], None] = lambda key, text: None
        self.solved: Callable[[str], None] = lambda key: None
        self.busy = False

    # ---- what waits -----------------------------------------------------------------------------------------------
    def waiting(self) -> list[Waiting]:
        return [Waiting(**x) for x in self.db.get("arrival") or []]

    def _save(self, rows: list[Waiting]) -> None:
        self.db.set("arrival", [asdict(w) for w in rows])

    def result(self, key: str) -> tuple[str, str]:
        """(short text, badge colour) for the list of finished downloads."""
        if any(w.key == key for w in self.waiting()):
            return f"wird in {' und '.join(self.servers.names)} geprüft", "load"
        got = (self.db.get("arrival_seen") or {}).get(key)
        return ("einsortiert", "ok") if got is None else (f"in {got} zu sehen", "ok") if got else ("auf dem Medienserver nicht zu sehen", "bad")

    def _seen(self, key: str, where: str) -> None:
        old = {k: v for k, v in (self.db.get("arrival_seen") or {}).items() if k != key}
        self.db.set("arrival_seen", dict([*old.items(), (key, where)][-100:]))

    def imported(self, service: str, arr_id: int | None, title: str = "", episode: int | None = None) -> None:
        """Radarr/Sonarr put a file in place."""
        if not arr_id or not self.servers.names or not self.wanted():
            return
        rows, key, now = self.waiting(), f"{service}:{arr_id}", utcnow()
        w = next((x for x in rows if x.key == key), None)
        if w is None:
            rows.append(w := Waiting(key, title, now.isoformat(), ""))
        w.at, w.next, w.tries = now.isoformat(), (now + FIRST).isoformat(), 0
        w.episodes = sorted({*w.episodes, *([episode] if episode else [])})
        self._save(rows)

    # ---- where the servers keep it ------------------------------------------------------------------------------------
    def learn(self, there: Contents, movies: list[dict], series: list[dict]) -> None:
        """Pairs of folders from titles that both sides have: ("radarr", "/movies") is "/data/media/Filme" in Plex."""
        got: dict[str, Counter] = {}
        for service, kind, ext, items in (("radarr", "movie", "tmdbId", movies), ("sonarr", "series", "tvdbId", series)):
            for m in items:
                seen, folder = there.titles.get((kind, m.get(ext) or 0)), base(m.get("path") or "")
                if not seen or not folder:
                    continue
                root = "/".join(parts(m["path"])[:-1])
                for f in [*seen.files, *(x for fs in list(seen.episodes.values())[:3] for x in fs)]:
                    if f.server and folder in (low := [x.lower() for x in parts(f.path)]):
                        at = len(low) - 1 - low[::-1].index(folder)
                        cut = re.match(r"^[\\/]*" + r"[\\/]+".join(re.escape(x) for x in parts(f.path)[:at]), f.path)
                        if cut and at:
                            got.setdefault(f"{f.server}|{service}|{root}", Counter())[cut[0]] += 1
        if got:
            self.db.set("arrival_paths", {**(self.db.get("arrival_paths") or {}), **{k: c.most_common(1)[0][0] for k, c in got.items()}})

    def folders(self, server: str, service: str, path: str, roots: list[str]) -> list[str]:
        """The folder as this server calls it. roots: its library folders of this kind."""
        *root, name = parts(path)
        if known := (self.db.get("arrival_paths") or {}).get(f"{server}|{service}|{'/'.join(root)}"):
            return [join(known, [name])]
        if any(under(path, r) for r in roots):
            return [path]
        for n in range(len(root) - 1, -1, -1):  # /data/media/movies/X and /media/movies: the library with the same name
            if same := [r for r in roots if base(r) == root[n].lower()]:
                return [join(r, [*root[n + 1:], name]) for r in same]
        return [join(r, [name]) for r in roots]

    # ---- is it there --------------------------------------------------------------------------------------------------------
    async def _wanted(self, w: Waiting) -> tuple[str, dict, dict[Any, str]] | None:
        """(kind, title, {None | (season, episode): file name}); None: nothing to look for any more."""
        service, arr_id = w.key.split(":")
        svc = self.radarr if service == "radarr" else self.sonarr
        if svc is None:
            return None
        try:
            item = await svc.get(int(arr_id))
        except ArrError as e:
            if e.gone:  # deleted meanwhile
                return None
            raise
        if service == "radarr":
            f = item.get("movieFile") or {}
            return ("movie", item, {None: base(f.get("relativePath") or f.get("path") or "")}) if item.get("hasFile") else None
        eps = [e for e in await svc.episodes(int(arr_id)) if e.get("hasFile") and (not w.episodes or e["id"] in w.episodes)]
        files = {(e["seasonNumber"], e["episodeNumber"]): base((e.get("episodeFile") or {}).get("relativePath") or "") for e in eps}
        return ("series", item, files) if files else None

    async def _on_plex(self, acc: Any, kind: str, item: dict) -> dict[Any, set[str]]:
        """{None | (season, episode): names of the files Plex shows}"""
        p, out = self.servers.plex, {}
        for s in await p.sections(acc):
            if s.get("type") != ("movie" if kind == "movie" else "show"):
                continue
            for m in await p.section_items(acc, s["key"]):
                if px._ids(m)[0 if kind == "movie" else 1] != item.get("tmdbId" if kind == "movie" else "tvdbId"):
                    continue
                for x in [m] if kind == "movie" else await p.episodes(acc, str(m.get("ratingKey"))):
                    at = None if kind == "movie" else (int(x.get("parentIndex") or 0), int(x.get("index") or 0))
                    out.setdefault(at, set()).update(base(str(f.get("file") or "")) for v in x.get("Media") or [] for f in v.get("Part") or [])
        return out

    async def _on_jelly(self, kind: str, item: dict) -> dict[Any, set[str]]:
        j, out = self.servers.jelly, {}
        user, ext, folder = await j.admin(), str(item.get("tmdbId" if kind == "movie" else "tvdbId")), base(item.get("path") or "")
        for x in await j.items(user, "Movie" if kind == "movie" else "Series", fields="ProviderIds,Path"):
            ids = {k.lower(): str(v) for k, v in (x.get("ProviderIds") or {}).items()}
            if ids.get("tmdb" if kind == "movie" else "tvdb") != ext and folder not in [y.lower() for y in parts(x.get("Path") or "")]:
                continue
            files = await j.items(user, "Movie", fields="MediaSources,Path", ids=x["Id"]) if kind == "movie" else await j.episodes(user, x["Id"])
            for f in files:
                at = None if kind == "movie" else (int(f.get("ParentIndexNumber") or 0), int(f.get("IndexNumber") or 0))
                out.setdefault(at, set()).update(base(str(s.get("Path") or "")) for s in f.get("MediaSources") or [{"Path": f.get("Path")}])
        return out

    @staticmethod
    def _missing(want: dict[Any, str], shown: dict[Any, set[str]]) -> bool:
        """A file under its name. Servers that do not say names: the title is enough."""
        return any(at not in shown or (name and any(shown[at]) and name not in shown[at]) for at, name in want.items())

    async def missing(self, w: Waiting) -> tuple[dict[str, Any] | None, dict]:
        """({server: account} that do not show it, the title)."""
        got = await self._wanted(w)
        if got is None:
            return None, {}
        kind, item, want = got
        out: dict[str, Any] = {}
        if acc := self.servers.plex_owner():
            if self._missing(want, await self._on_plex(acc, kind, item)):
                out["Plex"] = acc
        if self.servers.jelly and self._missing(want, await self._on_jelly(kind, item)):
            out["Jellyfin"] = True
        return out, item

    # ---- telling the servers ------------------------------------------------------------------------------------------------
    async def announce(self, service: str, path: str, on: dict[str, Any]) -> bool:
        """Read this one folder. False: no library fits."""
        kind, ok = "movie" if service == "radarr" else "show", False
        if "Plex" in on:
            acc = on["Plex"]
            for s in [s for s in await self.servers.plex.sections(acc) if s.get("type") == kind]:
                roots = [str(x.get("path") or "") for x in s.get("Location") or []]
                for f in self.folders("Plex", service, path, roots):
                    if any(under(f, r) is not None for r in roots):
                        await self.servers.plex.scan(acc, str(s["key"]), f)
                        ok = True
        if "Jellyfin" in on:
            roots = await self.servers.jelly.roots("movies" if kind == "movie" else "tvshows")
            if folders := [f for f in self.folders("Jellyfin", service, path, roots) if any(under(f, r) is not None for r in roots)]:
                await self.servers.jelly.updated(folders)
                ok = True
        return ok

    async def tick(self) -> None:
        """Every minute."""
        if self.busy:
            return
        now = utcnow()
        self.busy = True
        try:
            for w in [x for x in self.waiting() if datetime.fromisoformat(x.next) <= now]:
                before = w.at
                try:
                    done = await self._look(w)
                except (ArrError, PlexError) as e:
                    log.info("Zu sehen, %s: %s", w.title, e)
                    done = datetime.fromisoformat(w.at) + GIVE_UP < utcnow()
                    w.next = (utcnow() + RETRY_DOWN).isoformat()
                rows = self.waiting()
                now_ = next((x for x in rows if x.key == w.key), None)
                if now_ is None or now_.at != before:
                    continue  # another file came meanwhile: that one counts
                self._save([x for x in rows if x.key != w.key] + ([] if done else [w]))
        finally:
            self.busy = False

    async def _look(self, w: Waiting) -> bool:
        """True: nothing more to do."""
        on, item = await self.missing(w)
        if on is None:
            return True
        where = " und ".join(self.servers.names)
        if not on:
            self.event(w.key, f"In {where} zu sehen")
            self._seen(w.key, where)
            self.solved(f"arrival:{w.key}")
            return True
        names, title = " und ".join(on), item.get("title") or w.title
        if w.tries > FOLDER_TRIES:
            self.event(w.key, f"In {names} nicht zu sehen, auch nach dem Einlesen")
            self._seen(w.key, "")
            self.problem(f"arrival:{w.key}", f"„{title}“ ist geladen, aber in {names} nicht zu sehen, auch nach dem Einlesen der Bibliothek. "
                                             f"Gehört der Ordner {item.get('path')} dort zu einer Bibliothek?")
            return True
        if w.tries < FOLDER_TRIES and await self.announce(w.key.split(":")[0], item.get("path") or "", on):
            self.event(w.key, f"In {names} eingetragen, der Ordner wird eingelesen")
        else:
            await self.servers.refresh(set(on))
            w.tries = FOLDER_TRIES
            self.event(w.key, f"In {names} noch nicht zu sehen, die Bibliothek wird eingelesen")
        w.next = (utcnow() + WAITS[min(w.tries, len(WAITS) - 1)]).isoformat()
        w.tries += 1
        return False
