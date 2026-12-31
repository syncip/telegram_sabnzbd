"""🗺 Direct search on a Newznab indexer (e.g. Treasure Maps), for what Radarr/Sonarr/Chaptarr do not find.

They miss releases with a German or odd name, or in a category that is not ticked. Here: search by id and by
every known title, and check in code that the release name really is the wanted title (`match_*`).
Release names are data from strangers: they are only compared, never followed.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

import httpx

log = logging.getLogger(__name__)

DAILY_MAX = 200  # own cap per day, below what indexers usually allow
LIMIT_PAUSE = 6 * 3600.0  # the indexer says "limit reached": leave it alone this long
MAX_NAMES = 5  # titles tried as text search (German, English, original, then other known names)

RES = re.compile(r"\b(2160|1080|720|576|480)[pi]\b|\b(4k|uhd)\b", re.I)
GERMAN = re.compile(r"\b(german|deutsch)\b", re.I)
SUBBED = re.compile(r"\b(german|deutsch)[ ._-]*(sub|subbed|subs|untertitel)\b", re.I)
# Filmed off the screen or with sound recorded in the cinema (LD/MD): never by itself
CAM = re.compile(r"\b(cam|hdcam|camrip|ts|hdts|telesync|tc|hdtc|telecine|screener|dvdscr|workprint|ld|md|"
                 r"line[ ._-]?dubbed|mic[ ._-]?dubbed)\b", re.I)
AUDIOBOOK = re.compile(r"\b(audiobook|hoerbuch|hörbuch|horbuch|hoerspiel|hörspiel|mp3|m4b|flac)\b", re.I)
YEAR = re.compile(r"^(19|20)\d\d$")
TAGS = set("""german deutsch dl ml multi dual dubbed 2160p 1080p 1080i 720p 576p 480p 4k uhd bluray bdrip brrip web
webrip webdl webhd dvdrip dvd hdtv hdrip remux extended unrated uncut remastered directors theatrical cut imax ac3 ac3d
eac3 eac3d dts dtsd dtshd aac truehd atmos proper repack rerip internal x264 x265 h264 h265 h 264 265 hevc avc av1 xvid
hdr hdr10 dv complete read nfo readnfo german1080p edition us uk""".split())


class IndexerError(Exception):
    limit = False  # the indexer said "limit reached"

    def __init__(self, text: str, limit: bool = False):
        super().__init__(text)
        self.limit = limit


@dataclass
class Nzb:
    title: str
    guid: str
    url: str
    size: int = 0
    cats: list[int] = field(default_factory=list)
    indexer: int = 0  # which one of ours it came from

    @property
    def tail(self) -> str:
        return tail(self.title)


# ---- release names -------------------------------------------------------------------------------------
def _strip(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def tokens(s: str, umlauts: bool = True) -> list[str]:
    """'Für immer & ewig' -> ['fuer', 'immer', 'ewig'] (umlauts=False: 'fur')."""
    s = (s or "").lower().replace("ß", "ss").replace("'", "").replace("’", "")
    if umlauts:
        s = s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    out = [t for t in re.split(r"[^a-z0-9]+", _strip(s)) if t and t not in ("and", "und")]
    return out[1:] if len(out) > 1 and out[0] in ("the", "der", "die", "das") else out


def tail(title: str) -> str:
    """The part after the name: from the year, SxxEyy, language or resolution on."""
    m = re.search(r"[ ._(\[-](?=(?:19|20)\d\d\b(?![ ._]+(?:19|20)\d\d\b)|s\d{1,2}(?:e\d+)?\b|german\b|\d{3,4}p\b)",
                  title, re.I)
    return title[m.end():] if m else ""


def resolution(title: str) -> int:
    m = RES.search(title.replace("_", " "))
    return 0 if not m else 2160 if m.group(2) else int(m.group(1))


def is_german(title: str) -> bool:
    t = title.replace("_", " ")
    return bool(GERMAN.search(t)) and not SUBBED.search(t)


FOREIGN = re.compile(r"\b(german|deutsch|french|truefrench|vff|vostfr|spanish|castellano|latino|italian|ita|dutch|"
                     r"polish|pldub|russian|rus|turkish|korean|japanese|hindi|tamil|telugu|czech|hungarian|danish|"
                     r"swedish|norwegian|finnish|nordic|portuguese|chinese|mandarin)\b", re.I)


def lang_fits(title: str, german: bool = True) -> bool:
    """German wanted: the name must say so. English wanted (no German in the profile): no other language named."""
    return is_german(title) if german else not FOREIGN.search(tail(title).replace("_", " "))


def is_cam(title: str) -> bool:
    return bool(CAM.search(tail(title).replace("_", " ")))


def _rest(title: str, names: list[str]) -> list[list[str]]:
    """What follows the name in the release, for every known name it starts with (longest name first)."""
    out = []
    for n in names:
        for uml in (True, False):
            want, have = tokens(n, uml), tokens(title, uml)
            if want and have[:len(want)] == want and len(have) > len(want):
                out.append((len(want), have[len(want):]))
    return [r for _, r in sorted(out, key=lambda x: -x[0])]


def match_movie(title: str, names: list[str], year: int | None) -> bool:
    if re.search(r"\bs\d{1,2}e\d+\b", title, re.I):
        return False
    for rest in _rest(title, names):
        at = next((i for i, t in enumerate(rest) if YEAR.match(t)), None)
        if at is None:
            if rest[0] in TAGS:
                return True
        elif all(t in TAGS for t in rest[:at]) and (not year or abs(int(rest[at]) - year) <= 1):
            return True
    return False


def parse_season(rest: list[str]) -> tuple[int, set[int]] | None:
    """(season, episodes; empty = whole season). None: not one season (or nothing recognised)."""
    i = 0
    while i < len(rest) and (YEAR.match(rest[i]) or rest[i] in TAGS):
        i += 1
    if i >= len(rest):
        return None
    if rest[i] in ("staffel", "season") and i + 1 < len(rest) and rest[i + 1].isdigit():
        return int(rest[i + 1]), set()
    m = re.fullmatch(r"s(\d{1,2})((?:e\d{1,3})*)", rest[i])
    if not m:
        return None
    eps = [int(x) for x in re.findall(r"\d+", m.group(2))]
    nxt = rest[i + 1] if i + 1 < len(rest) else ""
    if not eps and re.fullmatch(r"s?\d{1,2}", nxt):
        return None  # "S01-S05": several seasons
    if eps and (more := re.fullmatch(r"e(\d{1,3})", nxt)):  # "S01E01-E03"
        eps = list(range(eps[0], int(more.group(1)) + 1)) or eps
    return int(m.group(1)), set(eps)


def match_series(title: str, names: list[str]) -> tuple[int, set[int]] | None:
    for rest in _rest(title, names):
        if (hit := parse_season(rest)) is not None:
            return hit
    return None


def loose_season(title: str) -> tuple[int, set[int]] | None:
    """Season/episodes wherever they stand (the name itself was checked otherwise)."""
    t = tokens(title)
    at = next((i for i, x in enumerate(t) if re.fullmatch(r"s\d{1,2}(e\d{1,3})*", x)), None)
    return parse_season(t[at:]) if at is not None else None


def match_book(title: str, name: str, author: str) -> bool:
    if AUDIOBOOK.search(title.replace("_", " ").replace(".", " ")):
        return False
    main = re.split(r"[:(\[]| - ", name)[0]
    for uml in (True, False):
        have, want, who = set(tokens(title, uml)), tokens(main, uml), tokens(author, uml)
        if want and set(want) <= have and (not who or who[-1] in have):
            return True
    return False


def clean_name(name: str, title: str) -> str:
    """Job name for SABnzbd: the title as the library knows it (with year or SxxEyy) + quality, language and
    group of the release, so the import recognises it."""
    rest = re.sub(r"^(?:(?:(?:19|20)\d\d|s\d{1,2}(?:[ ._-]*e\d{1,3})*)\b[ ._)\]-]*)+", "", tail(title), flags=re.I)
    return re.sub(r"\.{2,}", ".", re.sub(r"[^\w.-]+", ".", _strip(f"{name}.{rest}"))).strip(".")[:200]


def book_name(author: str, name: str, title: str) -> str:
    ext = re.search(r"\b(epub|azw3|mobi|pdf)\b", title, re.I)
    raw = f"{author} - {name}" if author else name
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|]+', " ", raw)).strip()[:180] + (f" {ext[0].upper()}" if ext else "")


# ---- the API -------------------------------------------------------------------------------------------
class Newznab:
    def __init__(self, url: str, api_key: str, transport: httpx.AsyncBaseTransport | None = None):
        url = url.rstrip("/")
        self.url = url if url.endswith("/api") else url + "/api"
        self.api_key = api_key
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(30.0), transport=transport, follow_redirects=True)
        self.blocked_until = 0.0
        self._day, self._used = "", 0
        self.skipped = 0  # results of the last query that were not usable (password, no link)
        # Set by core/indexers.py: several indexers share limits, a cache and a count of every request
        self.ask: Callable[[dict], Awaitable[bytes]] | None = None
        self.free: Callable[[], bool] | None = None

    async def close(self) -> None:
        await self._http.aclose()

    def available(self, _kind: str | None = None) -> bool:
        if self.free is not None:
            return self.free()
        return time.time() >= self.blocked_until and (
            self._day != datetime.now().strftime("%Y-%m-%d") or self._used < DAILY_MAX)

    async def _get(self, **params: Any) -> list[Nzb]:
        if not self.available():
            raise IndexerError("Tageslimit des Indexers erreicht", True)
        if self.ask is not None:
            return self.parse(await self.ask({"extended": 1, **params}))
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self._day:
            self._day, self._used = today, 0
        self._used += 1
        try:
            return self.parse(await self.raw({"extended": 1, **params}))
        except IndexerError as e:
            if e.limit:
                self.blocked_until = time.time() + LIMIT_PAUSE
            raise

    async def raw(self, params: dict) -> bytes:
        """One question to the indexer, the answer as it came. IndexerError if it refuses."""
        try:
            r = await self._http.get(self.url, params={**params, "apikey": self.api_key})
        except httpx.HTTPError as e:
            raise IndexerError(f"Indexer nicht erreichbar ({type(e).__name__})") from None  # no URL: it has the key
        if r.status_code >= 400:
            raise IndexerError(f"Indexer antwortet mit HTTP {r.status_code}", r.status_code == 429)
        root = self._root(r.content)
        if root.tag == "error":
            code, text = root.get("code") or "", root.get("description") or "?"
            raise IndexerError(f"Indexer: {text[:120]} ({code})", code.startswith("5") or "limit" in text.lower())
        return r.content

    @staticmethod
    def _root(content: bytes) -> ET.Element:
        try:
            return ET.fromstring(content)
        except ET.ParseError:
            raise IndexerError("Indexer liefert kein XML (Adresse richtig?)") from None

    def parse(self, content: bytes) -> list[Nzb]:
        root = self._root(content)
        items = list(root.iter("item"))
        found = [n for n in map(self._item, items) if n is not None]
        self.skipped = len(items) - len(found)
        return found

    @staticmethod
    def _item(it: ET.Element) -> Nzb | None:
        attrs = [(a.get("name"), a.get("value") or "") for a in it if a.tag.endswith("}attr") or a.tag == "attr"]
        if any(k == "password" and v not in ("", "0") for k, v in attrs):
            return None
        enc = it.find("enclosure")
        url = (enc.get("url") if enc is not None else None) or it.findtext("link") or ""
        title = (it.findtext("title") or "").strip()
        if not title or not url.startswith(("http://", "https://")):
            return None
        raw = next((v for k, v in attrs if k == "size"), "") or (enc.get("length") if enc is not None else "") or "0"
        return Nzb(title, it.findtext("guid") or url, url, int(raw) if raw.isdigit() else 0,
                   [int(v) for k, v in attrs if k == "category" and v.isdigit()])

    async def caps(self) -> str:
        """For /check: two searches that every indexer must answer (Matrix by id and by name)."""
        parts, usable = [], 0
        for label, q in (("per ID", {"t": "movie", "imdbid": "0133093"}), ("per Name", {"t": "search", "q": "matrix 1999"})):
            n = len(await self._get(**q))
            usable += n
            parts.append(f"{label} {n} Treffer" + (f" (+{self.skipped} mit Passwort oder ohne Link)" if self.skipped else ""))
        text = "Test mit „Matrix“: " + ", ".join(parts)
        return f"{text} ✅" if usable else f"⚠️ {text}. Der Key wird angenommen, aber der Bot kann so nichts laden"

    async def _collect(self, queries: list[dict], lo: int, hi: int, enough: Any) -> list[Nzb]:
        """Run the queries one after the other until `enough` likes a result. Raises only if all failed."""
        out: dict[str, Nzb] = {}
        error, worked = None, False
        for q in queries:
            try:
                found = await self._get(**q)
                worked = True
            except IndexerError as e:
                error = e
                if not self.available():
                    break
                continue
            for n in found:
                main = [c for c in n.cats if c < 100_000]
                if not main or any(lo <= c < hi for c in main):
                    out.setdefault(n.guid, n)
            if any(enough(n) for n in out.values()):
                break
        if error and not worked:
            raise error
        return list(out.values())

    async def movie(self, names: list[str], year: int | None, imdb: str | None, enough: Any) -> list[Nzb]:
        q: list[dict] = [{"t": "movie", "imdbid": imdb.removeprefix("tt")}] if imdb else []
        q += [{"t": "search", "q": " ".join(tokens(n)) + (f" {year}" if year else "")} for n in names[:MAX_NAMES]]
        return await self._collect(q, 2000, 3000, enough)

    async def series(self, names: list[str], tvdb: int | None, season: int, episode: int | None,
                     enough: Any, german: bool = False) -> list[Nzb]:
        """german: at last also "<title> german" without a season, for releases with an unusual season name."""
        ep = {"ep": episode} if episode is not None else {}
        q: list[dict] = [{"t": "tvsearch", "tvdbid": tvdb, "season": season, **ep}] if tvdb else []
        label = f"s{season:02d}" + (f"e{episode:02d}" if episode is not None else "")
        q += [{"t": "search", "q": " ".join(tokens(n)) + f" {label}"} for n in names[:MAX_NAMES]]
        if german and names and episode is None:
            q.append({"t": "search", "q": " ".join(tokens(names[0])) + " german"})
        return await self._collect(q, 5000, 6000, enough)

    async def book(self, title: str, author: str, enough: Any) -> list[Nzb]:
        main = " ".join(tokens(re.split(r"[:(\[]| - ", title)[0]))
        who = tokens(author)
        q = [{"t": "search", "q": f"{' '.join(who)} {main}".strip()}]
        if who:
            q.append({"t": "search", "q": f"{who[-1]} {main}"})
        return await self._collect(q, 7000, 9000, enough)
