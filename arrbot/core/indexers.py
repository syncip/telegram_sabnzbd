"""🗺 All Usenet indexers with one shared count: who asked how often today, what is left, who may still search.

Radarr and Sonarr search first and must never run into a limit because of us: a reserve of every daily limit is theirs.
How much was used is known from
- the indexer itself (`<newznab:apilimits>` in its answers) – then everything that was not us was "alle anderen",
- the own count of every request, also the release lists that Radarr/Sonarr fetch for us,
- the counting post (web/zaehler.py), if Radarr/Sonarr ask the indexer through this program: then every program is known.
Used like one single indexer by the autopilot (`available`, `movie`, `series`, `book`)."""

from __future__ import annotations

import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlsplit

from ..sources import newznab
from ..sources.arr import ArrError
from ..sources.newznab import DAILY_MAX, LIMIT_PAUSE, IndexerError, Nzb
from .db import Database

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS indexers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, api_key TEXT NOT NULL, kinds TEXT NOT NULL,
    max_searches INTEGER, max_grabs INTEGER, enabled INTEGER NOT NULL DEFAULT 1, said TEXT, blocked_until REAL NOT NULL DEFAULT 0,
    blocked_why TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS indexer_calls (indexer INTEGER NOT NULL, at REAL NOT NULL, who TEXT NOT NULL, what TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS indexer_calls_at ON indexer_calls(indexer, what, at);
"""
DAY = 86400.0  # indexers count the last 24 hours
CACHE = 15 * 60.0  # the same question within this time is not asked again
CACHE_MAX = 200
RESERVE = 50  # percent of the limit kept for Radarr and Sonarr
RESERVES = (25, 50, 75)
KINDS = {"movie": "Filme", "series": "Serien", "book": "Bücher"}
US = "Medienzentrale"
SEARCH, GRAB = "search", "grab"


@dataclass
class Indexer:
    id: int
    name: str
    url: str
    api_key: str
    kinds: list[str]
    max_searches: int | None = None
    max_grabs: int | None = None
    enabled: bool = True
    said: dict = field(default_factory=dict)  # {"at", "used", "max", "grabs", "gmax"}: what it reported itself
    blocked_until: float = 0.0
    blocked_why: str = ""
    error: str = ""

    @property
    def blocked(self) -> bool:
        return time.time() < self.blocked_until

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower().removeprefix("api.").removeprefix("www.")


@dataclass
class Count:
    """The last 24 hours on one indexer, searches or downloads."""

    used: int
    limit: int | None
    ours: int
    who: dict[str, int]
    others_known: bool  # false: nobody tells us what the other programs used
    source: str  # indexer | eigen | angenommen | ""  – where the limit comes from

    @property
    def others(self) -> int:
        return max(self.used - self.ours, 0)

    @property
    def pct(self) -> float:
        return 100 * self.used / self.limit if self.limit else 0.0


def limits_of(content: bytes) -> dict:
    """What the indexer says about its limits in an answer, {} if nothing."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return {}
    for el in root.iter():
        if el.tag.endswith("}apilimits") or el.tag == "apilimits":
            got = {k: int(v) for k, a in (("used", "apicurrent"), ("max", "apimax"), ("grabs", "grabcurrent"), ("gmax", "grabmax"))
                   if (v := el.get(a) or "").isdigit()}
            return {"at": time.time(), **got} if "used" in got else {}
    return {}


class Indexers:
    def __init__(self, db: Database, env: tuple[str, str] | None = None):
        """env: (address, key) from docker-compose.yml, taken over once as the first indexer."""
        self.db = db
        db.script(SCHEMA)
        self._clients: dict[int, Any] = {}
        self._cache: dict[tuple, tuple[float, bytes]] = {}
        self._arr: dict[str, tuple[float, list[str]]] = {}  # Radarr/Sonarr -> addresses of their indexers
        self.on_error: Callable[[Indexer, str], None] = lambda _i, _t: None
        self._adopt(env)
        db.run("DELETE FROM indexer_calls WHERE at<?", (time.time() - 8 * DAY,))

    # ---- the list ------------------------------------------------------------------------------------------------
    def _adopt(self, env: tuple[str, str] | None) -> None:
        old = self.db.get("indexer_env")
        if not env or not all(env) or old == list(env):
            return
        row = self.db.one("SELECT id FROM indexers WHERE url=?", (old[0],)) if old else None
        if row:  # changed in docker-compose.yml
            self.db.run("UPDATE indexers SET url=?, api_key=? WHERE id=?", (*env, row["id"]))
        elif not self.db.one("SELECT id FROM indexers WHERE url=?", (env[0],)):
            self.add((urlsplit(env[0]).hostname or "Indexer").removeprefix("api.").removeprefix("www."), *env)
        self.db.set("indexer_env", list(env))

    @staticmethod
    def _make(r: Any) -> Indexer:
        return Indexer(r["id"], r["name"], r["url"], r["api_key"], [k for k in r["kinds"].split(",") if k], r["max_searches"], r["max_grabs"],
                       bool(r["enabled"]), json.loads(r["said"]) if r["said"] else {}, r["blocked_until"], r["blocked_why"], r["error"])

    def all(self) -> list[Indexer]:
        return [self._make(r) for r in self.db.all("SELECT * FROM indexers ORDER BY id")]

    def get(self, ix: int) -> Indexer | None:
        r = self.db.one("SELECT * FROM indexers WHERE id=?", (ix,))
        return self._make(r) if r else None

    def add(self, name: str, url: str, api_key: str, kinds: list[str] | None = None, max_searches: int | None = None,
            max_grabs: int | None = None) -> int:
        cur = self.db.run("INSERT INTO indexers(name, url, api_key, kinds, max_searches, max_grabs) VALUES (?,?,?,?,?,?)",
                          (name, url, api_key, ",".join(kinds or KINDS), max_searches, max_grabs))
        return int(cur.lastrowid or 0)

    def change(self, ix: int, **values: Any) -> None:
        if "kinds" in values:
            values["kinds"] = ",".join(values["kinds"])
        self.db.run(f"UPDATE indexers SET {', '.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), ix))  # noqa: S608 - own names
        if {"url", "api_key"} & set(values):
            self._clients.pop(ix, None)
            self.db.run("UPDATE indexers SET said=NULL, blocked_until=0, blocked_why='', error='' WHERE id=?", (ix,))

    def remove(self, ix: int) -> None:
        self._clients.pop(ix, None)
        self.db.run("DELETE FROM indexers WHERE id=?", (ix,))
        self.db.run("DELETE FROM indexer_calls WHERE indexer=?", (ix,))

    @property
    def reserve(self) -> int:
        return self.db.get("indexer_reserve", RESERVE)

    @reserve.setter
    def reserve(self, pct: int) -> None:
        self.db.set("indexer_reserve", max(0, min(int(pct), 95)))

    @property
    def posts(self) -> dict[str, str]:
        """The counting post: program -> its key. Empty = switched off."""
        return self.db.get("indexer_posts", {})

    # ---- counting ------------------------------------------------------------------------------------------------
    def record(self, ix: int, who: str, what: str = SEARCH, n: int = 1) -> None:
        for _ in range(n):
            self.db.run("INSERT INTO indexer_calls VALUES (?,?,?,?)", (ix, time.time(), who, what))

    def seen(self, ix: int, who: str) -> bool:
        """This program came through the counting post lately."""
        return self.db.one("SELECT 1 FROM indexer_calls WHERE indexer=? AND who=? AND at>? LIMIT 1", (ix, who, time.time() - DAY)) is not None

    def count(self, i: Indexer, what: str = SEARCH) -> Count:
        now = time.time()
        who = {r["who"]: r["n"] for r in self.db.all("SELECT who, COUNT(*) n FROM indexer_calls WHERE indexer=? AND what=? AND at>? GROUP BY who",
                                                    (i.id, what, now - DAY))}
        used, ours = sum(who.values()), who.get(US, 0)
        key, top = ("used", "max") if what == SEARCH else ("grabs", "gmax")
        said = i.said if i.said.get("at", 0) > now - DAY and key in i.said else None
        if said:
            since = self.db.one("SELECT COUNT(*) n FROM indexer_calls WHERE indexer=? AND what=? AND at>?", (i.id, what, said["at"]))["n"]
            used = max(used, said[key] + since)
        own = i.max_searches if what == SEARCH else i.max_grabs
        told = i.said.get(top) or None
        limit, source = (min(own, told), "eigen" if own < told else "indexer") if own and told else (own, "eigen") if own else \
            (told, "indexer") if told else (DAILY_MAX, "angenommen") if what == SEARCH else (None, "")
        return Count(used, limit, ours, who, bool(said) or len(who) > (US in who), source)

    def left_for_us(self, i: Indexer, what: str = SEARCH) -> int:
        """How many own requests are still allowed: never into the part kept for the others, never over the limit."""
        c = self.count(i, what)
        if c.limit is None:
            return 10**6
        return max(c.limit - max(c.others, round(c.limit * self.reserve / 100)) - c.ours, 0)

    def usable(self, i: Indexer, kind: str | None = None) -> bool:
        return i.enabled and not i.blocked and (kind is None or kind in i.kinds) and self.left_for_us(i) > 0

    def state(self, i: Indexer) -> tuple[str, str, str]:
        """(badge, its colour, sentence) for the page."""
        if not i.enabled:
            return "aus", "", ""
        if i.blocked:
            return "Pause", "bad", f"{i.blocked_why or 'Limit erreicht'}, weiter um {datetime.fromtimestamp(i.blocked_until):%H:%M} Uhr"
        if i.error:
            return "Störung", "bad", i.error
        if self.left_for_us(i) <= 0:
            return "Reserve", "warn", "Der Rest bleibt für Radarr und Sonarr, wir suchen hier heute nicht mehr"
        return "bereit", "ok", ""

    # ---- asking --------------------------------------------------------------------------------------------------
    def client(self, i: Indexer) -> Any:
        if i.id not in self._clients:
            c = newznab.Newznab(i.url, i.api_key)
            c.ask = lambda params, ix=i.id: self._ask(ix, params)
            c.free = lambda ix=i.id: (now := self.get(ix)) is not None and self.usable(now)
            self._clients[i.id] = c
        return self._clients[i.id]

    async def _ask(self, ix: int, params: dict) -> bytes:
        i = self.get(ix)
        if i is None or not self.usable(i):
            raise IndexerError("Der Anteil der Medienzentrale am Tageslimit ist verbraucht", True)
        return await self.fetch(i, params, US)

    async def fetch(self, i: Indexer, params: dict, who: str) -> bytes:
        """One counted question to an indexer, for us or (counting post) for another program. Same question: from the cache."""
        key = (i.id, *sorted((k, str(v)) for k, v in params.items() if v not in (None, "")))
        hit = self._cache.get(key)
        if hit and hit[0] > time.time() - CACHE:
            return hit[1]
        if i.blocked:
            raise IndexerError(i.blocked_why or "Request limit reached", True)
        if params.get("t") != "caps":
            self.record(i.id, who)
        try:
            content = await self.client(i).raw(params)
        except IndexerError as e:
            self._failed(i, e)
            raise
        if i.error:
            self.change(i.id, error="")
        if said := limits_of(content):
            self.change(i.id, said=json.dumps(said))
        if len(self._cache) >= CACHE_MAX:
            for k in sorted(self._cache, key=lambda k: self._cache[k][0])[:CACHE_MAX // 4]:
                del self._cache[k]
        self._cache[key] = (time.time(), content)
        return content

    def _failed(self, i: Indexer, e: IndexerError) -> None:
        if e.limit:
            log.info("%s: %s, Pause", i.name, e)
            self.change(i.id, blocked_until=time.time() + LIMIT_PAUSE, blocked_why="Limit erreicht")
        else:
            self.change(i.id, error=str(e)[:200])
            self.on_error(i, str(e))

    def grabbed(self, ix: int, who: str = US) -> None:
        if ix:
            self.record(ix, who, GRAB)

    def may_grab(self, ix: int) -> bool:
        i = self.get(ix) if ix else None
        return i is None or self.left_for_us(i, GRAB) > 0

    # ---- used like one indexer by the autopilot --------------------------------------------------------------------
    def available(self, kind: str | None = None) -> bool:
        return any(self.usable(i, kind) for i in self.all())

    async def _each(self, kind: str, search: Any, enough: Any) -> list[Nzb]:
        """One indexer after the other until one has something good. Raises only if none could answer."""
        out: list[Nzb] = []
        error, worked = None, False
        for i in self.all():
            if not self.usable(i, kind):
                continue
            try:
                found = await search(self.client(i))
                worked = True
            except IndexerError as e:
                error = e
                continue
            for n in found:
                n.indexer = i.id
            out += found
            if any(enough(n) for n in found):
                break
        if error and not worked:
            raise error
        return [n for n in out if self.may_grab(n.indexer)]

    async def movie(self, names: list[str], year: int | None, imdb: str | None, enough: Any) -> list[Nzb]:
        return await self._each("movie", lambda c: c.movie(names, year, imdb, enough), enough)

    async def series(self, names: list[str], tvdb: int | None, season: int, episode: int | None, enough: Any, german: bool = False) -> list[Nzb]:
        return await self._each("series", lambda c: c.series(names, tvdb, season, episode, enough, german), enough)

    async def book(self, title: str, author: str, enough: Any) -> list[Nzb]:
        return await self._each("book", lambda c: c.book(title, author, enough), enough)

    async def search(self, text: str) -> list[tuple[Indexer, list[Nzb], str]]:
        """Direct search from the page: every indexer that still may."""
        out = []
        for i in self.all():
            if not i.enabled:
                continue
            if not self.usable(i):
                out.append((i, [], self.state(i)[2]))
                continue
            try:
                found = await self.client(i)._get(t="search", q=text)
                for n in found:
                    n.indexer = i.id
                out.append((i, found, ""))
            except IndexerError as e:
                out.append((i, [], str(e)))
        return out

    # ---- release lists that Radarr/Sonarr fetch for us ---------------------------------------------------------------
    async def of_arr(self, svc: Any) -> list[Indexer] | None:
        """Our indexers that this program asks directly. None: it uses others that we do not know (e.g. through Prowlarr)."""
        at, urls = self._arr.get(svc.kind, (0.0, []))
        if at < time.time() - 3600:
            try:
                rows = await svc._req("GET", "/indexer") or []
            except ArrError:
                return None
            urls = [str(f.get("value") or "") for r in rows if r.get("enableInteractiveSearch", r.get("enable", True))
                    for f in r.get("fields") or [] if f.get("name") == "baseUrl"]
            self._arr[svc.kind] = (time.time(), urls)
        mine, unknown = {i.host: i for i in self.all()}, False
        out = []
        for u in urls:
            if re.search(r"/zaehlstelle/\d+", u):  # counted by the post itself
                if (i := self.get(int(re.search(r"/zaehlstelle/(\d+)", u)[1]))) is not None:  # type: ignore[index]
                    out.append(i)
                continue
            host = (urlsplit(u).hostname or "").lower().removeprefix("api.").removeprefix("www.")
            if host in mine:
                out.append(mine[host])
            else:
                unknown = True
        return None if unknown and not out else out

    async def listed(self, svc: Any) -> None:
        """Radarr/Sonarr fetched a release list for us: one search on each of their indexers (the post counts by itself)."""
        for i in await self.of_arr(svc) or []:
            if not self.seen(i.id, svc.kind):
                self.record(i.id, US)

    async def may_list(self, svc: Any, kind: str) -> bool:
        """Is there an indexer left that may be asked through Radarr/Sonarr?"""
        known = [i for i in self.all() if i.enabled and kind in i.kinds]
        if not known:
            return True  # nothing to protect
        used = await self.of_arr(svc)
        return any(self.usable(i) for i in (used or known))

    async def test(self, i: Indexer) -> tuple[bool, str]:
        """One real search: does the key work, does the indexer tell its limits?"""
        try:
            self._cache.clear()
            found = self.client(i).parse(await self.fetch(i, {"extended": 1, "t": "search", "q": "matrix 1999"}, US))
        except IndexerError as e:
            return False, str(e)
        now = self.get(i.id) or i
        says = (f"Er meldet seinen Verbrauch: {now.said['used']} von {now.said.get('max', '?')} Anfragen." if now.said.get("used") is not None
                else "Er meldet keinen Verbrauch, bitte das Limit selbst eintragen.")
        return True, f"{i.name} antwortet ({len(found)} Treffer für „Matrix“). {says}"

    async def caps(self) -> str:
        """For /check."""
        out = []
        for i in self.all():
            if i.enabled:
                ok, text = await self.test(i) if self.usable(i) else (True, f"{i.name}: {self.state(i)[2]}")
                out.append(("✅ " if ok else "⚠️ ") + text)
        return "\n".join(out) or "keiner eingetragen"

    async def close(self) -> None:
        for c in self._clients.values():
            await c.close()

