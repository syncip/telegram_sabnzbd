"""Plex and Jellyfin side by side: who is linked, what each user has watched, what is on the server.

`accounts()` and `library(a)` look like Plex to the older code (media.py, plex.sync), a Jellyfin user is just another account."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from ..sources import plex
from ..sources.jellyfin import Jellyfin, JellyfinError, height
from ..sources.plex import PlexError
from . import dupes
from .db import Database

log = logging.getLogger(__name__)

DETAILS = 4000  # titles per round whose audio tracks are asked from Plex, then remembered
AT_ONCE = 40  # of them in one request
CODE_NAME = {"de": "German", "en": "English", "fr": "French", "es": "Spanish", "it": "Italian", "ja": "Japanese"}

SCHEMA = "CREATE TABLE IF NOT EXISTS server_audio (media TEXT PRIMARY KEY, langs TEXT NOT NULL);"


@dataclass
class JellyAccount:
    user_id: int
    username: str
    ident: str


@dataclass
class File:
    """One version on the server."""

    res: int  # 0: unknown
    langs: list[str] | None  # None: not known (yet)
    path: str = ""
    server: str = ""  # Plex | Jellyfin


@dataclass
class Shown:
    """One title as the media servers show it."""

    kind: str
    ext: int
    title: str
    year: int | None
    files: list[File] = field(default_factory=list)  # movie
    episodes: dict[tuple[int, int], list[File]] = field(default_factory=dict)
    on: list[str] = field(default_factory=list)  # Plex | Jellyfin


@dataclass
class Contents:
    titles: dict[tuple[str, int], Shown] = field(default_factory=dict)
    metas: dict[str, list[dict]] = field(default_factory=dict)  # server -> titles with their versions, for dupes.find
    pending: int = 0  # audio tracks still to be asked


def _res(raw: Any) -> int:
    n = dupes.norm_resolution(raw)
    return {"576": 480}.get(n, int(n)) if n.isdigit() else 480 if n == "sd" and raw else 0


class Servers:
    def __init__(self, client: plex.Plex, store: plex.PlexStore, jelly: Jellyfin | None, db: Database, is_admin: Callable[[int], bool]):
        self.plex, self.store, self.jelly, self.db, self.is_admin = client, store, jelly, db, is_admin
        db.script(SCHEMA)

    # ---- who ------------------------------------------------------------------------------------------------
    def jelly_of(self, uid: int) -> JellyAccount | None:
        got = self.db.get(f"jelly:{uid}")
        return JellyAccount(uid, got[1], got[0]) if got and self.jelly else None

    def link_jelly(self, uid: int, ident: str, name: str) -> None:
        self.db.set(f"jelly:{uid}", [ident, name])

    def unlink_jelly(self, uid: int) -> None:
        self.db.run("DELETE FROM kv WHERE key=?", (f"jelly:{uid}",))

    def accounts(self) -> list[Any]:
        rows = self.db.all("SELECT key FROM kv WHERE key LIKE 'jelly:%'")
        jelly = [self.jelly_of(int(r["key"][6:])) for r in rows]
        return [*self.store.all(), *(a for a in jelly if a)]

    def plex_owner(self) -> plex.Account | None:
        all_ = self.store.all()
        return next((a for a in all_ if self.is_admin(a.user_id)), None) or next(iter(all_), None)

    @property
    def names(self) -> list[str]:
        return [n for n, on in (("Plex", self.plex_owner()), ("Jellyfin", self.jelly)) if on]

    async def library(self, a: Any) -> list[plex.Item]:
        if isinstance(a, JellyAccount):
            if self.jelly is None:
                raise JellyfinError("Jellyfin ist nicht eingerichtet.")
            return await self.jelly.library(a.ident)
        return await self.plex.library(a)

    # ---- what is there ----------------------------------------------------------------------------------------
    async def refresh(self, only: set[str] | None = None) -> None:
        """Read whole libraries (only: names of servers). PlexError if a server does not answer."""
        if (acc := self.plex_owner()) and (only is None or "Plex" in only):
            await self.plex.refresh_libraries(acc)
        if self.jelly and (only is None or "Jellyfin" in only):
            await self.jelly.refresh()

    async def contents(self) -> Contents:
        """Everything on every server. PlexError if one does not answer: half a list would look like missing files."""
        out = Contents()
        if acc := self.plex_owner():
            await self._plex(acc, out)
        if self.jelly:
            await self._jelly(out)
        return out

    @staticmethod
    def _title(out: Contents, server: str, kind: str, ext: int, title: str, year: int | None) -> Shown:
        t = out.titles.setdefault((kind, ext), Shown(kind, ext, title, year))
        if server not in t.on:
            t.on.append(server)
        return t

    async def _plex(self, acc: plex.Account, out: Contents) -> None:
        metas, known = await self._lists(acc)
        shows = {k: self._title(out, "Plex", "series", tvdb, m.get("title") or "?", m.get("year")) for k, (tvdb, m) in known.items()}
        out.metas["Plex"] = metas
        out.pending = await self._audio(acc, metas)
        for m in metas:
            files = [self._plex_file(x) for x in m.get("Media") or []]
            if m.get("type") == "episode":
                show = shows.get(str(m.get("grandparentRatingKey")))
                if show and m.get("index") is not None:
                    show.episodes.setdefault((int(m.get("parentIndex") or 0), int(m["index"])), []).extend(files)
            elif tmdb := plex._ids(m)[0]:
                self._title(out, "Plex", "movie", tmdb, m.get("title") or "?", m.get("year")).files.extend(files)

    async def _lists(self, acc: plex.Account) -> tuple[list[dict], dict[str, tuple[int, dict]]]:
        """All films and episodes of Plex, and its shows: {key: (TVDB id, show)}."""
        libs = await self.plex.sections(acc)
        ask = [(s, what) for s in libs for what in {"movie": ("films",), "show": ("shows", "episodes")}.get(s.get("type"), ())]
        got = await asyncio.gather(*(self.plex.section_items(acc, s["key"], episodes=what == "episodes") for s, what in ask))
        metas: list[dict] = []
        shows: dict[str, tuple[int, dict]] = {}
        for (s, what), items in zip(ask, got):
            if what == "shows":
                shows |= {str(m.get("ratingKey")): (tvdb, m) for m in items if (tvdb := plex._ids(m)[1])}
            else:
                metas += [m | {"_library": s.get("title")} for m in items]
        for m in metas:
            if show := shows.get(str(m.get("grandparentRatingKey"))):
                m["_show"] = show[0]  # the same show in two libraries is one show
        return metas, shows

    async def versions(self, step: Callable[..., None]) -> tuple[str, list[dict], int]:
        """For duplicates: (server, its titles, how many of them have audio tracks still to be asked). Only one server: both usually
        show the same files, and only Plex deletes a single file safely. Audio tracks only of what is there more than once."""
        if acc := self.plex_owner():
            metas, _ = await self._lists(acc)
            twice = [m for g in dupes.groups(metas) for m in g]
            return "Plex", metas, await self._audio(acc, twice, lambda n, of: step("Tonspuren werden gelesen", n, of))
        if self.jelly:
            out = Contents()
            await self._jelly(out)
            return "Jellyfin", out.metas["Jellyfin"], 0
        return "", [], 0

    @staticmethod
    def _plex_file(m: dict) -> File:
        parts = m.get("Part") or []
        langs = m.get("_langs")
        return File(_res(m.get("videoResolution")), langs, str(parts[0].get("file") or "") if parts else "", "Plex")

    async def _audio(self, acc: plex.Account, metas: list[dict], step: Callable[[int, int], None] = lambda n, of: None) -> int:
        """The lists come without audio tracks. They are asked once per file and remembered. Returns how many are left for next time."""
        known = {r["media"]: r["langs"] for r in self.db.all("SELECT * FROM server_audio")}

        def key(m: dict) -> str:
            return f"{m.get('id')}:{sum(int(p.get('size') or 0) for p in m.get('Part') or [])}"

        new = [m for m in metas if any(key(x) not in known for x in m.get("Media") or [])]
        ask = list(dict.fromkeys(str(m.get("ratingKey")) for m in new[:DETAILS]))
        sem, done = asyncio.Semaphore(4), 0

        def learn(full: list[dict]) -> None:
            for x in (x for m in full for x in m.get("Media") or []):
                langs = [s.get("languageCode") or s.get("language") or "" for p in x.get("Part") or [] for s in p.get("Stream") or []
                         if s.get("streamType") == 2]
                known[key(x)] = ",".join(langs) if langs else "?"
                self.db.run("INSERT OR REPLACE INTO server_audio VALUES (?,?)", (key(x), known[key(x)]))

        async def some(keys: list[str]) -> None:
            nonlocal done
            async with sem:
                try:
                    full = await self.plex.details(acc, keys)
                except PlexError as e:
                    log.info("Tonspuren von %s Titeln: %s", len(keys), e)
                    full = []
                learn(full)
                for k in set(keys) - {str(m.get("ratingKey")) for m in full}:  # one that is gone can spoil the whole answer
                    try:
                        learn([await self.plex.metadata(acc, k)])
                    except PlexError as e:
                        log.info("Tonspuren von %s: %s", k, e)
                        if "nicht erreichbar" in str(e):
                            break
                done += len(keys)
                step(done, len(ask))

        await asyncio.gather(*(some(ask[i:i + AT_ONCE]) for i in range(0, len(ask), AT_ONCE)))
        for m in metas:
            for x in m.get("Media") or []:
                raw = known.get(key(x))
                x["_langs"] = names(raw.split(",")) if raw else None
                if raw and x.get("Part"):  # for dupes.find
                    x["Part"][0]["Stream"] = [{"streamType": 2, "languageCode": c} for c in raw.split(",") if c != "?"]
        return max(0, len(new) - DETAILS)

    async def _jelly(self, out: Contents) -> None:
        assert self.jelly is not None
        admin = await self.jelly.admin()
        shows = {}
        for x in await self.jelly.items(admin, "Series", fields="ProviderIds"):
            tvdb = {k.lower(): v for k, v in (x.get("ProviderIds") or {}).items()}.get("tvdb")
            if str(tvdb or "").isdigit():
                shows[x["Id"]] = self._title(out, "Jellyfin", "series", int(tvdb), x.get("Name") or "?", x.get("ProductionYear"))
        metas = out.metas["Jellyfin"] = []
        for x in await self.jelly.items(admin, "Movie,Episode", fields="ProviderIds,MediaSources,Path"):
            sources = x.get("MediaSources") or []
            files, media = [], []
            for s in sources:
                streams = s.get("MediaStreams") or []
                video = next((v for v in streams if v.get("Type") == "Video"), {})
                audio = [v.get("Language") or "" for v in streams if v.get("Type") == "Audio"]
                path, res = s.get("Path") or "", height(video)
                files.append(File(res, names(audio) if audio else None, path, "Jellyfin"))
                media.append({"id": s.get("Id"), "videoCodec": video.get("Codec") or "", "videoResolution": str(res or ""), "bitrate": int(s.get("Bitrate") or 0) // 1000,
                              "duration": int(s.get("RunTimeTicks") or x.get("RunTimeTicks") or 0) // 10_000,
                              "Part": [{"file": path, "size": s.get("Size") or 0,
                                        "Stream": [{"streamType": 2, "languageCode": a} for a in audio]}]})
            meta = {"ratingKey": x.get("Id"), "title": x.get("Name"), "year": x.get("ProductionYear"), "Media": media}
            if x.get("Type") == "Episode":
                show = shows.get(x.get("SeriesId"))
                if x.get("IndexNumber") is None:
                    continue
                meta |= {"type": "episode", "grandparentRatingKey": x.get("SeriesId"), "parentIndex": x.get("ParentIndexNumber"),
                         "grandparentTitle": show.title if show else x.get("SeriesName") or "?", "index": x["IndexNumber"], "_show": show.ext if show else None}
                if show:
                    show.episodes.setdefault((int(x.get("ParentIndexNumber") or 0), int(x["IndexNumber"])), []).extend(files)
            else:
                tmdb = {k.lower(): v for k, v in (x.get("ProviderIds") or {}).items()}.get("tmdb")
                meta |= {"type": "movie", "Guid": [{"id": f"tmdb://{tmdb}"}] if tmdb else []}
                if str(tmdb or "").isdigit():
                    self._title(out, "Jellyfin", "movie", int(tmdb), x.get("Name") or "?", x.get("ProductionYear")).files.extend(files)
            metas.append(meta)


def names(codes: list[str]) -> list[str] | None:
    """["ger", "eng"] -> ["German", "English"]. None = not known: a track without a language could be the German one."""
    out, open_ = [], False
    for c in codes:
        if not c or c.lower() in ("und", "?", "unknown", "mul"):
            open_ = True
        elif c.lower() != "zxx":
            code = dupes.norm_language(c) or c.lower()
            out.append(CODE_NAME.get(code, code))
    return None if not out or (open_ and "German" not in out) else list(dict.fromkeys(out))
