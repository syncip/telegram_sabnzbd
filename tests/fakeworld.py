"""A whole fake household for tests and the demo page: Radarr, Sonarr, Chaptarr, SABnzbd, Plex, Jellyfin, TMDB and two
indexers behind one httpx transport. It keeps state: a wish is searched, "downloaded" (`step`) and shows up in Plex.
All titles are made up. Use `world.install(monkeypatch)`: every httpx client without its own transport talks to it."""

from __future__ import annotations

import functools
import json
import math
import random
import re
import struct
import zlib
from datetime import datetime, timedelta, timezone

import httpx

from arrbot.ai.llm import Turn
from arrbot.config import ArrConfig, Config, LLMConfig

GB = 2**30
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731
iso = lambda days=0.0: (NOW() + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
unix = lambda days=0.0: int((NOW() + timedelta(days=days)).timestamp())  # noqa: E731

LANG = {"German": 4, "English": 1, "French": 2, "Spanish": 3, "Italian": 5}
CODES = {"German": "ger", "English": "eng"}


def items(*allowed):
    """Quality list of a profile."""
    out = []
    for i, (name, res) in enumerate((("SDTV", 480), ("WEBDL-720p", 720), ("WEBDL-1080p", 1080), ("WEBDL-2160p", 2160)), 1):
        out.append({"quality": {"id": i, "name": name, "resolution": res}, "items": [], "allowed": res in allowed})
    return out


def release(title, res=1080, langs=("German",), size=8.0, why=(), indexer="Schatzkarte", age=3):
    return {"guid": title, "indexerId": 1, "indexer": indexer, "title": title, "size": int(size * GB), "age": age,
            "rejected": bool(why), "rejections": list(why), "seeders": None, "protocol": "usenet",
            "quality": {"quality": {"id": 3, "name": f"WEBDL-{res}p", "resolution": res}},
            "languages": [{"id": LANG.get(x, 0), "name": x} for x in langs]}


def bare(meta):
    """Plex lists titles without their audio tracks."""
    return {**meta, "Media": [{**m, "Part": [{k: v for k, v in p.items() if k != "Stream"} for p in m["Part"]]} for m in meta["Media"]]}


@functools.cache
def picture(n: int, w=220, h=330) -> bytes:
    """An invented poster: evening sky, sun, two ranges of hills."""
    r = random.Random(n)
    top, low, sun = ([r.randint(*x) for _ in range(3)] for x in ((20, 110), (120, 235), (225, 255)))
    x0, y0, size = r.randint(40, 180), r.randint(70, 170), r.randint(18, 44)
    waves = [(r.uniform(.01, .04), r.uniform(0, 6), r.randint(8, 30), base) for base in (210, 265)]
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            px = [int(a + (b - a) * y / h) for a, b in zip(top, low)]
            if (x - x0) ** 2 + (y - y0) ** 2 < size ** 2:
                px = sun
            for i, (f, s, amp, base) in enumerate(waves):
                if y > base + amp * math.sin(x * f + s):
                    px = [v // (2 + 2 * i) for v in top]
            raw += bytes(px)
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))  # noqa: E731
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes(raw))) \
        + chunk(b"IEND", b"")


class FakeWorld:
    def __init__(self):
        self.next = 1000
        self.calls: list[tuple[str, str, str]] = []  # (host, method, path)
        self.no_poster: set[int] = set()
        self.down: set[str] = set()  # hosts that do not answer
        self.commands: list[tuple[str, dict]] = []
        self.deleted: list[tuple[str, str]] = []
        self.added_urls: list[dict] = []
        self.slots: list[dict] = []
        self.sab_history: list[dict] = []
        self.sab_paused = False
        self.speed_limits: list[str] = []
        self.history = {"radarr": [], "sonarr": []}
        self.queue = {"radarr": [], "sonarr": [], "chaptarr": []}
        self.releases: dict[tuple[str, int], list[dict]] = {}
        self.unmapped = {"radarr": [{"name": "Alte Fähre", "path": "/movies/Alte Fähre"}], "sonarr": []}
        self.stuck = ""  # why finished downloads are not imported
        self.auto: set = set()  # tmdb/tvdb ids a search finds a release for
        self.ep_langs: dict[int, list[str]] = {}  # episodes that differ from their show on the server
        self.scan_works = True
        self.hides_new = False  # the servers do not notice new files by themselves
        self.hidden: set[tuple[str, int]] = set()  # (server, tmdb id | episode id)
        self.scans: list[tuple[str, str]] = []  # (server, folder) that were read on their own
        self.locations = {"movie": ["/data/movies"], "show": ["/data/tv"]}  # as the servers call them
        self.sections_refreshed = 0
        # indexers: what they say about their limits (None: they say nothing)
        self.ix = {"ix1": {"key": "eins", "hits": 40, "max": 200, "grabs": 5, "gmax": 50, "say": True, "error": None},
                   "ix2": {"key": "zwei", "hits": 0, "max": 100, "grabs": 0, "gmax": 20, "say": False, "error": None}}
        self.sab_warnings: list[dict] = []
        self.book_import: list[dict] = []  # what Chaptarr finds in a stuck download
        self.warnings: dict[str, list[dict]] = {}  # app -> what it says about itself
        self.arr_indexers: list[dict] = [{"id": 1, "name": "Schatzkarte", "enable": True, "enableInteractiveSearch": True, "implementation": "Newznab",
                                          "fields": [{"name": "baseUrl", "value": "http://ix1"}, {"name": "categories", "value": [2030, 2040, 5030, 5040]}]}]
        self.ix_queries: list[tuple[str, dict]] = []
        self.nzbs: list[tuple[str, int, int]] = []  # (title, size, category)
        self.profiles = {n: [{"id": 1, "name": "Standard Deutsch", "items": items(720, 1080), "cutoff": 3, "minFormatScore": 0,
                              "upgradeAllowed": True, "formatItems": [], "language": {"id": 4, "name": "German"}},
                             {"id": 2, "name": "4K", "items": items(1080, 2160), "cutoff": 4, "minFormatScore": 0,
                              "upgradeAllowed": True, "formatItems": [], "language": {"id": 4, "name": "German"}}]
                         for n in ("radarr", "sonarr")}
        self.formats = {"radarr": [], "sonarr": []}
        self.books: dict[int, dict] = {}
        self.book_files: dict[int, list[dict]] = {}
        self.book(501, "Tiefdruck", "Mara Beispiel", foreign="b1")
        self._library()

    # ---- the library ---------------------------------------------------------------------------------------
    def _id(self):
        self.next += 1
        return self.next

    def movie(self, tmdb, title, year, *, have=None, langs=("German",), named=None, res=1080, added=-30, genres=("Drama",),
              monitored=True, profile=1, available=True, digital=None, plex=True, plex_res=None, watched=None, lib=True, runtime=100,
              jelly=True):
        """have: GB on disk (None: missing). watched: {token: days since} of who saw it."""
        m = {"tmdbId": tmdb, "title": title, "originalTitle": title, "year": year, "imdbId": f"tt{tmdb:07d}", "runtime": runtime,
             "overview": f"{title}: ein erfundener Film für die Vorschau.", "genres": list(genres), "status": "released",
             "images": [], "ratings": {"tmdb": {"value": 7.1, "votes": 900}}, "alternateTitles": [],
             "digitalRelease": digital or f"{year}-06-01T00:00:00Z", "inCinemas": f"{year}-01-10T00:00:00Z",
             "collection": None}
        self.known_movies[tmdb] = m
        if not lib:
            return m
        m.update(id=self._id(), monitored=monitored, qualityProfileId=profile, hasFile=have is not None, isAvailable=available,
                 added=iso(added), sizeOnDisk=int((have or 0) * GB), path=f"/movies/{title} ({year})", rootFolderPath="/movies")
        if have is not None:
            self._movie_file(m, res, langs, named or langs, int(have * GB))
            if plex:
                self.on_server["movie"][tmdb] = {"res": plex_res or res, "langs": list(langs), "seen": dict(watched or {}),
                                                 "added": unix(added), "copies": 1, "jelly": jelly}
        self.movies[m["id"]] = m
        return m

    def _movie_file(self, m, res, langs, named, size):
        m["movieFile"] = {"id": self._id() + 50000, "movieId": m["id"], "size": size, "dateAdded": iso(),
                          "relativePath": f"{m['title']}.mkv", "quality": {"quality": {"name": f"WEBDL-{res}p", "resolution": res}},
                          "languages": [{"id": LANG[x], "name": x} for x in named],
                          "mediaInfo": {"audioLanguages": "/".join(CODES[x] for x in langs), "resolution": f"x{res}"}}
        m.update(hasFile=True, sizeOnDisk=size)

    def show(self, tvdb, title, year, seasons, *, tmdb=None, ended=True, monitored=True, profile=1, lib=True, added=-60,
             genres=("Drama",), size=2.0, langs=("German", "English"), plex=True, watched=None, server_langs=None, seen_part=None):
        """seasons: {number: "xx-~"} – x there, - missing, ~ not aired yet."""
        s = {"tvdbId": tvdb, "tmdbId": tmdb or tvdb + 500000, "title": title, "year": year, "status": "ended" if ended else "continuing",
             "overview": f"{title}: eine erfundene Serie für die Vorschau.", "genres": list(genres), "images": [],
             "ratings": {"value": 7.8, "votes": 500}, "alternateTitles": [], "network": "Beispiel-TV", "titleSlug": str(tvdb),
             "seasons": [{"seasonNumber": n, "monitored": True} for n in seasons], "plan": seasons}
        self.known_shows[tvdb] = s
        if not lib:
            return s
        s.update(id=self._id(), monitored=monitored, qualityProfileId=profile, added=iso(added), path=f"/tv/{title}", rootFolderPath="/tv")
        self.shows[s["id"]] = s
        self._episodes(s, langs, size)
        if plex:
            self.on_server["series"][tvdb] = {"seen": dict(watched or {}), "added": unix(added), "part": dict(seen_part or {}),
                                              "langs": list(server_langs or langs), "res": 1080}
        return s

    def _episodes(self, s, langs, size, monitored=True):
        self.eps[s["id"]] = eps = []
        total = sum(len(v) for v in s["plan"].values())
        n = 0
        for season, plan in s["plan"].items():
            for i, c in enumerate(plan, 1):
                n += 1
                e = {"id": self._id(), "seriesId": s["id"], "seasonNumber": season, "episodeNumber": i, "title": f"Teil {i}",
                     "airDateUtc": iso(3 + i if c == "~" else -7.0 * (total - n) - 5), "monitored": monitored, "hasFile": False}
                eps.append(e)
                if c == "x":
                    self._episode_file(e, langs, size)

    def _episode_file(self, e, langs, size, res=1080):
        fid = self._id() + 100000
        e.update(hasFile=True, episodeFileId=fid)
        e["episodeFile"] = {"id": fid, "seriesId": e["seriesId"], "seasonNumber": e["seasonNumber"], "size": int(size * GB),
                            "relativePath": f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}.German.mkv", "dateAdded": iso(),
                            "quality": {"quality": {"name": f"WEBDL-{res}p", "resolution": res}},
                            "languages": [{"id": LANG[x], "name": x} for x in langs],
                            "mediaInfo": {"audioLanguages": "/".join(CODES[x] for x in langs)}}

    def _series(self, s):
        """With the statistics Sonarr counts."""
        eps, now = self.eps.get(s["id"], []), iso()
        out = {k: v for k, v in s.items() if k != "plan"}

        def stats(es):
            files = [e for e in es if e["hasFile"]]
            aired = [e for e in es if e["airDateUtc"] <= now and (e["monitored"] or e["hasFile"])]
            nxt = min((e["airDateUtc"] for e in es if e["airDateUtc"] > now), default=None)
            return {"episodeFileCount": len(files), "episodeCount": len(aired), "totalEpisodeCount": len(es), "nextAiring": nxt,
                    "sizeOnDisk": sum(e["episodeFile"]["size"] for e in files)}

        out["statistics"] = stats([e for e in eps if e["seasonNumber"] > 0])
        out["seasons"] = [{**x, "statistics": stats([e for e in eps if e["seasonNumber"] == x["seasonNumber"]])} for x in s["seasons"]]
        out["nextAiring"] = out["statistics"]["nextAiring"]
        return out

    def _library(self):
        self.known_movies, self.known_shows, self.movies, self.shows, self.eps = {}, {}, {}, {}, {}
        self.on_server = {"movie": {}, "series": {}}
        a, b = "tok-admin", "tok-lena"  # Plex accounts; both saw / only one
        m, s = self.movie, self.show
        m(11, "Salz und Eisen", 2025, have=22, res=2160, profile=2, added=0, langs=("German", "English"))
        m(12, "Windstille", 2019, have=5.8, res=720, added=-200, watched={a: 41, b: 50})
        m(13, "Nachtfähre", 2021, have=14.2, added=-300, watched={a: 63, b: 70})
        m(14, "Kupferberg", 2022, have=9.6, added=-90, watched={a: 35})
        m(15, "Der Leuchtturmwärter", 2014, have=11, added=-700, watched={a: 420, b: 430})
        m(16, "Sand im Getriebe", 2018, have=8.3, added=-210)
        m(17, "Stille Wasser", 2017, have=12.7, added=-270, langs=("English",), named=("German",))
        m(18, "Kalter Hafen", 2020, have=7.4, added=-20, langs=("English",))
        m(19, "Frisch geladen", 2024, have=6.1, added=0, plex=False)
        m(20, "Das letzte Stellwerk", 2023, added=-2)
        m(21, "Rote Erde", 2016, added=-9)
        m(22, "Nordlicht", 2024, added=0)
        m(23, "Kaltes Wasser", 2027, added=-5, available=False, digital=iso(22))
        for i, t in enumerate(("Das Tor", "Der Turm", "Die Insel", "Der Sturm"), 1):
            m(30 + i, f"Sturmkinder: {t}", 2000 + i * 2, have=9 if i <= 2 else None, lib=i <= 2, added=-400,
              watched={a: 100} if i == 1 else None)
        m(41, "Zwei links, zwei rechts", 1998, lib=False, genres=("Comedy",), runtime=84)
        m(42, "Pudding für alle", 2005, lib=False, genres=("Comedy", "Family"), runtime=81)
        m(43, "Der Fahrplan", 2012, lib=False, genres=("Thriller",), runtime=117)
        m(44, "Kometenjahr", 2024, lib=False, genres=("Science Fiction",), runtime=131)
        s(71, "Hafenlichter", 2024, {1: "xxxxxxxx", 2: "xxxxxx--"}, ended=False, genres=("Crime",), seen_part={a: 5})
        s(72, "Station Arktis", 2025, {1: "xxx---"}, added=-1)
        s(73, "Die Kartografin", 2022, {1: "xxxx", 2: "xxxx", 3: "xxxx~~"}, ended=False, watched={b: 2})
        s(74, "Zweite Reihe", 2019, {1: "xxxxxx", 2: "xxxxxx"}, watched={a: 35, b: 38}, server_langs=("English",))
        s(75, "Winterhafen", 2012, {1: "xxxx", 2: "xxxx", 3: "xxxx"}, added=-900, watched={a: 730, b: 740})
        s(76, "Das blaue Haus", 2021, {1: "xxxxxx"}, added=-220)
        s(81, "Zwei Brüder und ein Sofa", 2003, {n: "-" * 8 for n in range(1, 13)}, lib=False, genres=("Comedy",))
        self.on_server["movie"][99] = {"title": "Alte Fähre", "year": 1995, "res": 1080, "langs": ["German"], "seen": {}, "added": unix(-800),
                                       "copies": 1, "jelly": True}
        self.known_movies[99] = {"tmdbId": 99, "title": "Alte Fähre", "originalTitle": "Alte Fähre", "year": 1995, "genres": [], "images": [],
                                 "status": "released"}
        self.on_server["movie"][16]["copies"] = 2  # Sand im Getriebe: twice in Plex
        self.collections = {5: ("Sturmkinder Filmreihe", [31, 32, 33, 34])}
        for i in (31, 32, 33, 34):
            self.known_movies[i]["collection"] = {"title": "Sturmkinder Filmreihe", "tmdbId": 5}
        ids = {x["title"]: x["id"] for x in [*self.movies.values(), *self.shows.values()]}
        self.ids = ids
        self.releases[("radarr", ids["Das letzte Stellwerk"])] = [
            release("Das.letzte.Stellwerk.2023.1080p.WEB.h264-A", langs=("English",), why=["Language is not wanted"]),
            release("Das.letzte.Stellwerk.2023.720p.WEB.h264-B", 720, ("English",), 3, ["Language is not wanted"])]
        hafen = [e for e in self.eps[ids["Hafenlichter"]] if not e["hasFile"]]
        self.releases[("sonarr", hafen[0]["id"])] = [
            release("Hafenlichter.S02E07.German.720p.WEB.h264", 720, size=1.1, why=["WEBDL-720p is not wanted in profile"], age=9),
            release("Hafenlichter.S02E07.1080p.WEB.h264", 1080, ("English",), 2.2, ["Language is not wanted"], age=16)]

    # ---- time goes on ---------------------------------------------------------------------------------------
    def start(self, app, item, title, eps=(), size=8.0, nzo=None):
        """A download starts: queue entries and SABnzbd slot."""
        nzo = nzo or f"nzo{self._id()}"
        self.slots.append({"nzo_id": nzo, "filename": title, "status": "Downloading" if not self.slots else "Queued", "percentage": "0",
                           "mb": str(size * 1024), "mbleft": str(size * 1024), "timeleft": "0:08:00", "index": len(self.slots)})
        for e in eps or [None]:
            q = {"id": self._id(), "downloadId": nzo, "title": title, "size": size * GB, "sizeleft": size * GB, "status": "downloading",
                 "trackedDownloadStatus": "ok", "trackedDownloadState": "downloading"}
            if app == "radarr":
                q.update(movieId=item["id"], movie=item)
            else:
                q.update(seriesId=item["id"], series=item, episodeId=e["id"], seasonNumber=e["seasonNumber"], episode=e)
            self.queue[app].append(q)
            self._event(app, "grabbed", q, e)
        return nzo

    def _event(self, app, kind, q, e):
        rec = {"id": self._id(), "eventType": kind, "date": iso(), "downloadId": q["downloadId"], "sourceTitle": q["title"],
               "quality": {"quality": {"name": "WEBDL-1080p"}}, "data": {"indexer": "Schatzkarte"}}
        rec.update({k: q[k] for k in ("movieId", "movie", "seriesId", "series", "episodeId") if k in q})
        if e:
            rec["episode"] = e
        self.history[app].append(rec)

    def step(self, pct=100):
        """The running downloads reach pct; at 100 they are imported and visible on the media server."""
        for slot in list(self.slots):
            slot.update(percentage=str(pct), mbleft=str(float(slot["mb"]) * (100 - pct) / 100), status="Downloading")
            if pct < 100:
                continue
            if self.stuck:
                for q in [q for a in ("radarr", "sonarr") for q in self.queue[a] if q["downloadId"] == slot["nzo_id"]]:
                    q.update(status="completed", trackedDownloadState="importPending", trackedDownloadStatus="warning",
                             statusMessages=[{"title": q["title"], "messages": [self.stuck]}])
                continue
            self.slots.remove(slot)
            self.sab_history.append({"nzo_id": slot["nzo_id"], "status": "Completed"})
            for app in ("radarr", "sonarr"):
                for q in [q for q in self.queue[app] if q["downloadId"] == slot["nzo_id"]]:
                    self.queue[app].remove(q)
                    if app == "radarr":
                        m = self.movies[q["movieId"]]
                        self._movie_file(m, 1080, ("German", "English"), ("German", "English"), int(q["size"]))
                        self.on_server["movie"][m["tmdbId"]] = {"res": 1080, "langs": ["German", "English"], "seen": {}, "added": unix(),
                                                                "copies": 1, "jelly": True}
                        self._hide(m["tmdbId"])
                    else:
                        e = q["episode"]
                        self._episode_file(e, ("German", "English"), 2.0)
                        s = self.shows[q["seriesId"]]
                        self.ep_langs[e["id"]] = ["German", "English"]
                        self._hide(e["id"])
                        self.on_server["series"].setdefault(s["tvdbId"], {"seen": {}, "part": {}, "added": unix(), "langs": ["German"], "res": 1080})
                    self._event(app, "downloadFolderImported", q, q.get("episode"))

    def _hide(self, ident):
        if self.hides_new:
            self.hidden |= {("plex", ident), ("jelly", ident)}

    # ---- transport -------------------------------------------------------------------------------------------
    def install(self, monkeypatch=None):
        real, world = httpx.AsyncClient.__init__, self

        def init(client, *a, **kw):
            if kw.get("transport") is None:
                kw["transport"] = httpx.MockTransport(world.handle)
            real(client, *a, **kw)

        if monkeypatch:
            monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
        else:
            httpx.AsyncClient.__init__ = init

    def handle(self, req: httpx.Request) -> httpx.Response:
        host, path, method = req.url.host, req.url.path, req.method
        self.calls.append((host, method, path))
        if host in self.down:
            raise httpx.ConnectError("weg", request=req)
        q = dict(req.url.params)
        body = None
        if req.content and "json" in req.headers.get("content-type", ""):
            body = json.loads(req.content)
        fn = {"radarr": self._arr, "sonarr": self._arr, "chaptarr": self._chaptarr, "sab": self._sab, "plex": self._plex, "plex.tv": self._plextv,
              "api.themoviedb.org": self._tmdb, "ix1": self._indexer, "ix2": self._indexer, "jelly": self._jelly}.get(host)
        out = fn(host, method, path, q, body, req) if fn else None
        if isinstance(out, httpx.Response):
            return out
        if out is None:
            return httpx.Response(404, json={"message": "NotFound"})
        return httpx.Response(200, json=out)

    # ---- Radarr and Sonarr -----------------------------------------------------------------------------------
    def _arr(self, app, method, path, q, body, req):
        p = path.removeprefix("/api/v3")
        radarr = app == "radarr"
        if m := re.fullmatch(r"/mediacover/(\d+)/poster-500.jpg", p):
            return httpx.Response(200, content=picture(int(m[1])), headers={"content-type": "image/png"}) if int(m[1]) not in self.no_poster \
                else httpx.Response(404)
        if p == "/system/status":
            return {"version": "5.0", "appName": app}
        if p == "/qualityprofile":
            if method == "POST":
                body = {**body, "id": self._id()}
                self.profiles[app].append(body)
                return body
            return self.profiles[app]
        if m := re.fullmatch(r"/qualityprofile/(\d+)", p):
            return next(x for x in self.profiles[app] if x["id"] == int(m[1]))
        if p == "/customformat":
            if method == "POST":
                body = {**body, "id": self._id()}
                self.formats[app].append(body)
                return body
            return self.formats[app]
        if p == "/language":
            return [{"id": i, "name": n} for n, i in LANG.items()] + [{"id": -1, "name": "Any"}, {"id": -2, "name": "Original"}]
        if p == "/rootfolder":
            return [{"id": 1, "path": "/movies" if radarr else "/tv", "accessible": True, "freeSpace": 1800 * GB,
                     "unmappedFolders": self.unmapped[app]}]
        if p == "/diskspace":
            return [{"path": "/", "freeSpace": 1800 * GB, "totalSpace": 12000 * GB}]
        if p == "/indexer":
            return self.arr_indexers
        if p == "/health":
            return self.warnings.get(app, [])
        if p in ("/indexer/testall", "/downloadclient/testall"):
            self.warnings.pop(app, None)
            return [{"id": 1, "isValid": True}]
        if p == "/manualimport":
            return [{"path": f"/downloads/{x['title']}.mkv", "size": 5 * GB, "quality": {}, "languages": [], "rejections": [],
                     "episodes": [x["episode"]] if "episode" in x else []} for x in self.queue[app] if x["downloadId"] == q["downloadId"]]
        if p == "/downloadclient":
            return [{"enable": True, "implementation": "Sabnzbd", "fields": [
                {"name": "movieCategory" if radarr else "tvCategory", "value": "movies" if radarr else "tv"}]}]
        if p == "/history/since":
            return [h for h in self.history[app] if h["date"] >= q["date"]]
        if p == "/queue":
            return {"records": self.queue[app]}
        if m := re.fullmatch(r"/queue/(\d+)", p):
            gone = next((x for x in self.queue[app] if x["id"] == int(m[1])), None)
            if gone:
                self.queue[app].remove(gone)
                self.slots = [s for s in self.slots if s["nzo_id"] != gone["downloadId"]]
            return {}
        if p == "/calendar":
            start, end = q["start"], q["end"]
            if radarr:
                return [m for m in self.movies.values() if start <= m["digitalRelease"][:10] <= end]
            return [{**e, "series": self._series(self.shows[sid])} for sid, es in self.eps.items() for e in es
                    if start <= e["airDateUtc"][:10] <= end]
        if p == "/command":
            return self._command(app, body) if method == "POST" else []
        if p.startswith("/command/"):
            return {"id": 1, "status": "completed", "message": self.last_result}
        if p == "/release":
            if method == "POST":
                return self._grab(app, body["guid"])
            if "movieId" in q:
                return self.releases.get((app, int(q["movieId"])), [])
            if "episodeId" in q:
                return self.releases.get((app, int(q["episodeId"])), [])
            season = [e["id"] for e in self.eps.get(int(q["seriesId"]), []) if e["seasonNumber"] == int(q["seasonNumber"])]
            return [r for i in season for r in self.releases.get((app, i), [])]
        return self._movies(method, p, q, body) if radarr else self._shows(method, p, q, body)

    last_result = "0 reports downloaded."

    def _command(self, app, body):
        self.commands.append((app, body))
        n, got = body["name"], 0
        if n == "ManualImport":
            self.stuck = ""
            self.step()
        if n == "MoviesSearch":
            for i in body["movieIds"]:
                m = self.movies[i]
                if m["tmdbId"] in self.auto and not m["hasFile"]:
                    self.start("radarr", m, f"{m['title'].replace(' ', '.')}.{m['year']}.German.DL.1080p.WEB")
                    got += 1
        elif "Search" in n:
            sid = body.get("seriesId") or next((e["seriesId"] for es in self.eps.values() for e in es if e["id"] in body["episodeIds"]), 0)
            s = self.shows.get(sid)
            if s and s["tvdbId"] in self.auto:
                eps = [e for e in self.eps[sid] if not e["hasFile"] and e["monitored"] and e["airDateUtc"] <= iso()
                       and body.get("seasonNumber") in (None, e["seasonNumber"]) and ("episodeIds" not in body or e["id"] in body["episodeIds"])]
                for n_ in sorted({e["seasonNumber"] for e in eps}):
                    self.start("sonarr", s, f"{s['title'].replace(' ', '.')}.S{n_:02d}.German.DL.1080p.WEB", [e for e in eps if e["seasonNumber"] == n_])
                    got += 1
        self.last_result = f"{got} reports downloaded."
        return {"id": self._id(), "name": n, "status": "queued", "body": body}

    def _grab(self, app, guid):
        for (a, i), rels in self.releases.items():
            if a == app and (r := next((x for x in rels if x["guid"] == guid), None)):
                if app == "radarr":
                    self.start(app, self.movies[i], r["title"], size=r["size"] / GB)
                else:
                    e = next(e for es in self.eps.values() for e in es if e["id"] == i)
                    self.start(app, self.shows[e["seriesId"]], r["title"], [e], r["size"] / GB)
                return {}
        return httpx.Response(404, json={"message": "Release weg"})

    @staticmethod
    def _hits(known, term):
        words = re.findall(r"\w+", re.sub(r"\b(19|20)\d\d\b", "", term.lower()))
        return [x for x in known.values() if words and all(w in x["title"].lower() for w in words)]

    def _movies(self, method, p, q, body):
        if p == "/movie/lookup":
            return self._hits(self.known_movies, q["term"])
        if p == "/movie/lookup/tmdb":
            return self.known_movies.get(int(q["tmdbId"]))
        if p == "/movie":
            if method == "GET":
                return list(self.movies.values())
            m = self.known_movies[body["tmdbId"]]
            m.update({k: body[k] for k in ("qualityProfileId", "rootFolderPath", "monitored")}, id=self._id(), hasFile=False, isAvailable=True,
                     added=iso(), sizeOnDisk=0)
            m["path"] = body.get("path") or f"/movies/{m['title']} ({m['year']})"
            self.movies[m["id"]] = m
            if m["tmdbId"] in self.on_server["movie"] and body.get("path"):  # taken over with its file
                self._movie_file(m, 1080, ("German",), ("German",), 4 * GB)
            return m
        if (x := re.fullmatch(r"/movie/(\d+)", p)) and int(x[1]) in self.movies:
            i = int(x[1])
            if method == "DELETE":
                m = self.movies.pop(i)
                self.deleted.append(("radarr", m["title"]))
                if q.get("deleteFiles") == "true":
                    self.on_server["movie"].pop(m["tmdbId"], None)
                for k in ("id", "movieFile"):
                    m.pop(k, None)
                m["hasFile"] = False
                return {}
            if method == "PUT":
                self.movies[i].update({k: body[k] for k in ("monitored", "qualityProfileId") if k in body})
            return self.movies[i]
        if x := re.fullmatch(r"/moviefile/(\d+)", p):
            self.deleted.append(("moviefile", x[1]))
            return {}
        return None

    def _shows(self, method, p, q, body):
        if p == "/series/lookup":
            if q["term"].startswith("tvdb:"):
                s = self.known_shows.get(int(q["term"][5:]))
                return [self._series(s) if s.get("id") else {k: v for k, v in s.items() if k != "plan"}] if s else []
            return [self._series(s) if s.get("id") else {k: v for k, v in s.items() if k != "plan"} for s in self._hits(self.known_shows, q["term"])]
        if p == "/series":
            if method == "GET":
                return [self._series(s) for s in self.shows.values()]
            s = self.known_shows[body["tvdbId"]]
            s.update({k: body[k] for k in ("qualityProfileId", "rootFolderPath", "monitored", "seasons")}, id=self._id(), added=iso())
            self.shows[s["id"]] = s
            opt = body["addOptions"]
            self._episodes(s, ("German",), 2.0, monitored=opt["monitor"] not in ("none", "future"))
            if opt.get("searchForMissingEpisodes"):
                self._command("sonarr", {"name": "SeriesSearch", "seriesId": s["id"]})
            return self._series(s)
        if (x := re.fullmatch(r"/series/(\d+)", p)) and int(x[1]) in self.shows:
            s = self.shows[int(x[1])]
            if method == "DELETE":
                self.shows.pop(s["id"])
                self.deleted.append(("sonarr", s["title"]))
                if q.get("deleteFiles") == "true":
                    self.on_server["series"].pop(s["tvdbId"], None)
                s.pop("id")
                return {}
            if method == "PUT":
                s.update({k: body[k] for k in ("monitored", "qualityProfileId") if k in body})
                s["seasons"] = [{"seasonNumber": y["seasonNumber"], "monitored": y["monitored"]} for y in body["seasons"]]
            return self._series(s)
        if p == "/episode":
            return [e for e in self.eps.get(int(q["seriesId"]), []) if q.get("seasonNumber") in (None, str(e["seasonNumber"]))]
        if p == "/episode/monitor":
            for es in self.eps.values():
                for e in es:
                    if e["id"] in body["episodeIds"]:
                        e["monitored"] = body["monitored"]
            return []
        if x := re.fullmatch(r"/episode/(\d+)", p):
            return next((e for es in self.eps.values() for e in es if e["id"] == int(x[1])), None)
        if p == "/episodefile":
            return [e["episodeFile"] for e in self.eps.get(int(q["seriesId"]), []) if e["hasFile"]]
        if p.startswith("/episodefile/"):
            ids = body["episodeFileIds"] if body else [int(p.rsplit("/", 1)[1])]
            for es in self.eps.values():
                for e in es:
                    if e.get("episodeFileId") in ids:
                        self.deleted.append(("episodefile", str(e["episodeFileId"])))
                        e.update(hasFile=False, episodeFileId=0)
                        e.pop("episodeFile", None)
            return {}
        return None

    def book(self, i, title, author, *, have=False, monitored=True, foreign=None, release="2020-01-01"):
        b = {"id": i, "title": title, "foreignBookId": foreign or f"b{i}", "titleSlug": f"b{i}", "monitored": monitored, "grabbed": False,
             "author": {"authorName": author, "foreignAuthorId": f"a-{author}", "monitored": True}, "statistics": {"bookFileCount": int(have)},
             "releaseDate": release, "added": iso(-3), "images": [{"coverType": "cover", "url": f"/MediaCover/Book/{i}/cover.jpg"}]}
        self.books[i] = b
        return b

    def _chaptarr(self, app, method, path, q, body, req):
        p = path.removeprefix("/api/v1")
        if re.fullmatch(r"/MediaCover/Book/\d+/cover.jpg", p):
            return httpx.Response(200, content=picture(int(p.split("/")[3])), headers={"content-type": "image/png"})
        if p == "/manualimport":
            return self.book_import
        if p == "/book/monitor":
            for i in body["bookIds"]:
                self.books[i]["monitored"] = body["monitored"]
            return []
        if method == "DELETE" and (m := re.fullmatch(r"/queue/(\d+)", p)):
            self.queue["chaptarr"] = [x for x in self.queue["chaptarr"] if x["id"] != int(m[1])]
            return {}
        if p == "/command":
            self.commands.append(("chaptarr", body))
            return {"id": self._id(), "name": body["name"], "status": "queued"}
        if p == "/bookfile":
            return self.book_files.get(int(q["bookId"]), [])
        if method == "DELETE" and (m := re.fullmatch(r"/bookfile/(\d+)", p)):
            for i, files in self.book_files.items():
                self.book_files[i] = [f for f in files if f["id"] != int(m[1])]
            self.deleted.append(("chaptarr", m[1]))
            return {}
        shelf = list(self.books.values()) if q.get("mediaType") != "audiobook" else []
        if m := re.fullmatch(r"/book/(\d+)", p):
            return self.books.get(int(m[1]))
        return {"/system/status": {"version": "0.9"}, "/queue": {"records": self.queue["chaptarr"]}, "/health": [],
                "/rootfolder": [{"path": "/books", "ebook": True}], "/diskspace": [], "/book": shelf, "/book/lookup": shelf[:1], 
                "/release": [], "/qualityprofile": [], "/indexer": []}.get(p, {} if method in ("POST", "PUT") else None)

    # ---- SABnzbd, indexers --------------------------------------------------------------------------------------
    def _sab(self, app, method, path, q, body, req):
        form = dict(httpx.QueryParams(req.content.decode())) if method == "POST" else q
        mode = form.get("mode")
        if mode == "addurl":
            self.added_urls.append(form)
            nzo = f"nzo{self._id()}"
            self.slots.append({"nzo_id": nzo, "filename": form["nzbname"], "status": "Downloading", "percentage": "0", "mb": "8000",
                               "mbleft": "8000", "timeleft": "0:08:00", "index": len(self.slots)})
            return {"status": True, "nzo_ids": [nzo]}
        if mode == "warnings":
            return {"warnings": self.sab_warnings}
        if mode == "history":
            return {"history": {"slots": self.sab_history}}
        if mode in ("pause", "resume"):
            self.sab_paused = mode == "pause"
            return {"status": True}
        if form.get("name") == "speedlimit":
            self.speed_limits.append(form["value"])
            return {"status": True}
        if mode == "version":
            return {"version": "4.5"}
        return {"queue": {"paused": self.sab_paused, "slots": self.slots, "kbpersec": "43000" if self.slots else "0",
                          "speedlimit_abs": str(int((self.speed_limits or ["0"])[-1].rstrip("K")) * 1024)}}

    def _indexer(self, host, method, path, q, body, req):
        ix = self.ix[host]
        if q.get("apikey") != ix["key"]:
            return httpx.Response(200, text='<?xml version="1.0"?><error code="100" description="Incorrect user credentials"/>')
        t = q.get("t")
        self.ix_queries.append((host, {k: v for k, v in q.items() if k != "apikey"}))
        if t == "caps":
            return httpx.Response(200, text='<caps><server title="Schatzkarte"/><limits max="100" default="50"/><searching>'
                                            '<search available="yes"/><movie-search available="yes" supportedParams="q,imdbid,tmdbid"/>'
                                            '<tv-search available="yes" supportedParams="q,tvdbid,season,ep"/></searching></caps>')
        if ix["error"] or ix["hits"] >= ix["max"]:
            return httpx.Response(200, text='<?xml version="1.0"?><error code="500" description="Request limit reached"/>')
        ix["hits"] += 1
        words = re.findall(r"\w+", (q.get("q") or "").lower())
        hits = [n for n in self.nzbs if all(w in n[0].lower() for w in words)]
        rows = "".join(f'<item><title>{t_}</title><guid>{t_}</guid><pubDate>Mon, 28 Dec 2026 10:00:00 +0000</pubDate>'
                       f'<enclosure url="http://{host}/get/{t_}" length="{size}"/><newznab:attr name="category" value="{cat}"/></item>'
                       for t_, size, cat in hits)
        say = (f'<newznab:apilimits apicurrent="{ix["hits"]}" apimax="{ix["max"]}" grabcurrent="{ix["grabs"]}" grabmax="{ix["gmax"]}" '
               f'apioldesttime="{(NOW() - timedelta(hours=20)).strftime("%a, %d %b %Y %H:%M:%S +0000")}"/>') if ix["say"] else ""
        return httpx.Response(200, text='<rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>'
                                        f"{say}{rows}</channel></rss>")

    # ---- Plex ---------------------------------------------------------------------------------------------------
    def _media(self, key, x, n=0):
        return {"id": key * 10 + n, "videoResolution": {2160: "4k"}.get(x["res"], str(x["res"])), "height": x["res"], "bitrate": 8000 - 3000 * n,
                "Part": [{"id": key * 10 + n, "file": self._place(key, n), "size": (8 - 3 * n) * GB + hash(str(x["langs"])) % 1000, "Stream": [
                    {"streamType": 2, "languageCode": CODES[y], "language": y} for y in x["langs"]]}]}

    def _place(self, key, n):
        """The file as the media servers call it."""
        for m in self.movies.values():
            if m["tmdbId"] == key and m.get("movieFile"):
                return f"{self.locations['movie'][0]}{m['path'].removeprefix('/movies')}/{'' if not n else f'{n} '}{m['movieFile']['relativePath']}"
        for sid, es in self.eps.items():
            for e in es:
                if e["id"] == key and e.get("episodeFile") and sid in self.shows:
                    return f"{self.locations['show'][0]}{self.shows[sid]['path'].removeprefix('/tv')}/{e['episodeFile']['relativePath']}"
        return f"/data/{self.on_server['movie'].get(key, {}).get('folder', key)}/{key}-{n}.mkv"

    def twice(self, tmdb, *versions, arr=None):
        """More versions of a film in Plex: {res, langs, gb, min, file, rate}. arr: which of them Radarr knows."""
        self.on_server["movie"][tmdb]["versions"] = {tmdb * 10 + i: v for i, v in enumerate(versions)}
        if arr is not None:
            f = next(m for m in self.movies.values() if m["tmdbId"] == tmdb)["movieFile"]
            f.update(relativePath=versions[arr]["file"].rsplit("/", 1)[-1], size=int(versions[arr]["gb"] * GB))

    def _show_folder(self, folder, server):
        """A server reads one folder: what is in it can be seen from now on (only if the folder is really there under this name)."""
        roots = {"movie": "/movies", "show": "/tv"}
        for kind, items_ in (("movie", self.movies), ("show", self.shows)):
            for m in items_.values():
                if folder in [r + m["path"].removeprefix(roots[kind]) for r in self.locations[kind]] and self.scan_works:
                    if kind == "movie" and m["hasFile"]:
                        self.on_server["movie"].setdefault(m["tmdbId"], {"res": 1080, "langs": ["German"], "seen": {}, "added": unix(), "copies": 1, "jelly": True})
                    self.hidden -= {(server, x) for x in ([m["tmdbId"]] if kind == "movie" else [e["id"] for e in self.eps[m["id"]]])}

    @staticmethod
    def _version(i, v):
        return {"id": i, "videoResolution": {2160: "4k"}.get(v["res"], str(v["res"])), "height": v["res"], "bitrate": v.get("rate", 8000),
                "duration": v.get("min", 100) * 60000, "videoCodec": v.get("codec", "h264"),
                "Part": [{"id": i, "file": v["file"], "size": int(v["gb"] * GB), "Stream": [
                    {"streamType": 2, **({"languageCode": CODES[y]} if y in CODES else {})} for y in v["langs"]]}]}

    def _plex_movie(self, tmdb, x, tok):
        m, seen = self.known_movies.get(tmdb) or {}, x["seen"].get(tok)
        out = {"type": "movie", "ratingKey": str(tmdb), "title": m.get("title") or x.get("title"), "year": m.get("year") or x.get("year"),
               "Guid": [{"id": f"tmdb://{tmdb}"}], "Genre": [], "addedAt": x["added"], "duration": 6000000,
               "Media": [self._version(i, v) for i, v in x["versions"].items()] if "versions" in x else
               [self._media(tmdb, x if i == 0 else {**x, "res": 720}, i) for i in range(x["copies"])]}
        if seen is not None:
            out.update(viewCount=1, lastViewedAt=unix(-seen))
        elif x.get("half", {}).get(tok):
            out.update(viewOffset=2000000, lastViewedAt=unix(-1))
        return out

    def _plex_eps(self, tvdb, x, tok):
        s = self.known_shows[tvdb]
        eps = [e for e in self.eps.get(s.get("id"), []) if e["hasFile"]]
        n = len(eps) if tok in x["seen"] else x["part"].get(tok, 0)
        return [{"type": "episode", "ratingKey": str(e["id"]), "grandparentRatingKey": str(tvdb), "grandparentTitle": s["title"],
                 "parentIndex": e["seasonNumber"], "index": e["episodeNumber"], "title": e["title"], "addedAt": x["added"],
                 "Media": [self._media(e["id"], {**x, "langs": self.ep_langs.get(e["id"], x["langs"])})], **({"viewCount": 1, "lastViewedAt": unix(-x["seen"].get(tok, 3))} if i < n else {})}
                for i, e in enumerate(eps)]

    def _plex(self, host, method, path, q, body, req):
        tok = req.headers.get("X-Plex-Token")
        box = lambda **k: {"MediaContainer": k}  # noqa: E731
        if path == "/identity":
            return box(machineIdentifier="maschine", version="1.40")
        if method == "DELETE":
            m = re.fullmatch(r"/library/metadata/(\d+)/media/(\d+)", path)
            x = self.on_server["movie"][int(m[1])]
            if "versions" in x:
                del x["versions"][int(m[2])]
            else:
                x["copies"] -= 1
            self.deleted.append(("plex", m[2]))
            return {}
        if path == "/library/sections":
            return box(Directory=[{"key": "1", "type": "movie", "title": "Filme", "Location": [{"id": 1, "path": p} for p in self.locations["movie"]]},
                                  {"key": "2", "type": "show", "title": "Serien", "Location": [{"id": 2, "path": p} for p in self.locations["show"]]}])
        if path.endswith("/refresh") and "path" in q:
            self.scans.append(("plex", q["path"]))
            self._show_folder(q["path"], "plex")
            return httpx.Response(200)
        if path.endswith("/refresh"):
            self.sections_refreshed += 1
            if self.scan_works:
                for m in self.movies.values():
                    if m["hasFile"]:
                        self.on_server["movie"].setdefault(m["tmdbId"], {"res": 1080, "langs": ["German"], "seen": {}, "added": unix(), "copies": 1, "jelly": True})
            return {}
        if path == "/library/sections/1/all":
            return box(Metadata=[bare(self._plex_movie(t, x, tok)) for t, x in self.on_server["movie"].items() if ("plex", t) not in self.hidden])
        if path == "/library/sections/2/all":
            if q.get("type") == "4":
                return box(Metadata=[bare(e) for t, x in self.on_server["series"].items() for e in self._plex_eps(t, x, tok) if ("plex", int(e["ratingKey"])) not in self.hidden])
            out = []
            for t, x in self.on_server["series"].items():
                eps = self._plex_eps(t, x, tok)
                seen = [e for e in eps if e.get("viewCount")]
                s = self.known_shows[t]
                out.append({"type": "show", "ratingKey": str(t), "title": s["title"], "year": s["year"], "Guid": [{"id": f"tvdb://{t}"}],
                            "leafCount": len(eps), "viewedLeafCount": len(seen), "addedAt": x["added"],
                            **({"lastViewedAt": max(e["lastViewedAt"] for e in seen)} if seen else {})})
            return box(Metadata=out)
        if path == "/library/recentlyAdded":
            return box(Metadata=[self._plex_movie(t, x, tok) for t, x in self.on_server["movie"].items()])
        if m := re.fullmatch(r"/library/metadata/(\d+(?:,\d+)+)", path):
            got = [self._plex(host, method, f"/library/metadata/{i}", q, body, req) for i in m[1].split(",")]
            return box(Metadata=[x for g in got for x in g["MediaContainer"]["Metadata"]])
        if m := re.fullmatch(r"/library/metadata/(\d+)(/allLeaves)?", path):
            i = int(m[1])
            if m[2]:
                return box(Metadata=[e for e in self._plex_eps(i, self.on_server["series"][i], tok) if ("plex", int(e["ratingKey"])) not in self.hidden])
            if i in self.on_server["movie"]:
                return box(Metadata=[self._plex_movie(i, self.on_server["movie"][i], tok)])
            return box(Metadata=[e for t, x in self.on_server["series"].items() for e in self._plex_eps(t, x, tok) if e["ratingKey"] == str(i)])
        return box()

    def _plextv(self, host, method, path, q, body, req):
        if path == "/api/v2/pins":
            return {"id": 5, "code": "ABCD", "authToken": None}
        if path.startswith("/api/v2/pins/"):
            return {"id": 5, "code": "ABCD", "authToken": "tok-admin"}
        if path == "/api/v2/user":
            return {"username": "beispiel"}
        return [{"provides": "server", "name": "Regal", "clientIdentifier": "maschine", "owned": True, "accessToken": req.headers["X-Plex-Token"],
                 "connections": [{"uri": "http://plex:32400", "local": True}]}]

    # ---- Jellyfin -------------------------------------------------------------------------------------------------
    jelly_users = {"j1": ("Admin", "tok-admin", True), "j2": ("Lena", "tok-lena", False)}

    def _jelly(self, host, method, path, q, body, req):
        if path == "/System/Info/Public":
            return {"ServerName": "Regal", "Version": "10.10.3", "Id": "jf"}
        if path == "/Users/AuthenticateByName":
            hit = next((i for i, (n, _, _) in self.jelly_users.items() if n.lower() == body["Username"].lower()), None)
            if not hit or body["Pw"] != "geheim":
                return httpx.Response(401, text="")
            return {"User": {"Id": hit, "Name": self.jelly_users[hit][0], "Policy": {"IsAdministrator": self.jelly_users[hit][2]}},
                    "AccessToken": f"jt-{hit}", "ServerId": "jf"}
        if "jf-key" not in req.headers.get("Authorization", "") and "jt-" not in req.headers.get("Authorization", ""):
            return httpx.Response(401, text="")
        if path == "/Users":
            return [{"Id": i, "Name": n, "Policy": {"IsAdministrator": a}} for i, (n, _, a) in self.jelly_users.items()]
        if path == "/Library/VirtualFolders":
            return [{"Name": "Filme", "CollectionType": "movies", "Locations": self.locations["movie"]},
                    {"Name": "Serien", "CollectionType": "tvshows", "Locations": self.locations["show"]}, {"Name": "Musik", "CollectionType": "music", "Locations": ["/data/music"]}]
        if path == "/Library/Media/Updated":
            for u in body["Updates"]:
                self.scans.append(("jelly", u["Path"]))
                self._show_folder(u["Path"], "jelly")
            return httpx.Response(204)
        if m := re.fullmatch(r"/Shows/s(\d+)/Episodes", path):
            return {"Items": [e for e in self._jelly(host, "GET", "/Items", {"userId": q["userId"], "includeItemTypes": "Episode"}, None, req)["Items"]
                              if e["SeriesId"] == f"s{m[1]}"]}
        if path == "/Library/Refresh":
            self.sections_refreshed += 1
            return httpx.Response(204)
        if m := re.fullmatch(r"/Items/(\w+)", path):
            if method == "DELETE":
                self.deleted.append(("jellyfin", m[1]))
                return httpx.Response(204)
        if path == "/Items":
            tok = self.jelly_users[q["userId"]][1]
            types, out = q["includeItemTypes"], []

            def streams(x):
                return [{"Type": "Video", "Height": x["res"], "Width": x["res"] * 16 // 9}] + [
                    {"Type": "Audio", "Language": CODES[y]} for y in x["langs"]]

            def data(p, at):
                return {"Played": bool(p), "PlayedPercentage": 100 if p else 0, **({"LastPlayedDate": iso(-at)} if at is not None else {})}

            if "Movie" in types:
                for t, x in self.on_server["movie"].items():
                    if not x.get("jelly") or ("jelly", t) in self.hidden:
                        continue
                    pm = self._plex_movie(t, x, tok)
                    src = [{"Id": f"m{t}-{i}", "RunTimeTicks": 60_000_000_000, "Size": md["Part"][0]["size"], "Path": md["Part"][0]["file"], "MediaStreams": streams(
                        x if i == 0 else {**x, "res": 720})} for i, md in enumerate(pm["Media"])]
                    out.append({"Id": f"m{t}", "Type": "Movie", "Name": pm["title"], "ProductionYear": pm["year"], "ProviderIds": {"Tmdb": str(t)},
                                "DateCreated": datetime.fromtimestamp(x["added"], timezone.utc).isoformat(), "MediaSources": src,
                                "UserData": data(tok in x["seen"], x["seen"].get(tok))})
            if "Series" in types:
                for t, x in self.on_server["series"].items():
                    eps = self._plex_eps(t, x, tok)
                    left = sum(not e.get("viewCount") for e in eps)
                    s = self.known_shows[t]
                    out.append({"Id": f"s{t}", "Type": "Series", "Name": s["title"], "ProductionYear": s["year"], "ProviderIds": {"Tvdb": str(t)},
                                "RecursiveItemCount": len(eps), "DateCreated": datetime.fromtimestamp(x["added"], timezone.utc).isoformat(),
                                "UserData": {**data(not left, x["seen"].get(tok)), "UnplayedItemCount": left}})
            if "Episode" in types:
                for t, x in self.on_server["series"].items():
                    for e in self._plex_eps(t, x, tok):
                        if ("jelly", int(e["ratingKey"])) in self.hidden:
                            continue
                        out.append({"Id": f"e{e['ratingKey']}", "Type": "Episode", "Name": e["title"], "SeriesId": f"s{t}", "IndexNumber": e["index"],
                                    "ParentIndexNumber": e["parentIndex"], "MediaSources": [{"Id": f"e{e['ratingKey']}", "Size": 2 * GB, "Path": e["Media"][0]["Part"][0]["file"],
                                                                                            "MediaStreams": streams(x)}],
                                    "UserData": data(e.get("viewCount"), x["seen"].get(tok, 3) if e.get("viewCount") else None)})
            if "ids" in q:
                out = [x for x in out if x["Id"] == q["ids"]]
            start, limit = int(q.get("startIndex", 0)), int(q.get("limit", 10**6))
            return {"Items": out[start:start + limit], "TotalRecordCount": len(out)}
        return None

    # ---- TMDB -------------------------------------------------------------------------------------------------------
    def _tmdb(self, host, method, path, q, body, req):
        p = path.removeprefix("/3")
        rec = lambda m: {"id": m["tmdbId"], "title": m["title"], "original_title": m["title"], "release_date": f"{m['year']}-05-01",  # noqa: E731
                         "vote_average": 7.4, "vote_count": 800, "genre_ids": [35] if "Comedy" in m["genres"] else [53], "overview": m.get("overview", ""),
                         "poster_path": None}
        tv = lambda s: {"id": s["tmdbId"], "name": s["title"], "original_name": s["title"], "first_air_date": f"{s['year']}-01-01",  # noqa: E731
                        "vote_average": 7.9, "vote_count": 600, "genre_ids": [35], "overview": s["overview"], "poster_path": None}
        shows = {s["tmdbId"]: s for s in self.known_shows.values()}
        if p == "/configuration":
            return {"images": {}}
        if p == "/search/movie":
            return {"results": [rec(m) for m in self._hits(self.known_movies, q["query"])]}
        if p == "/search/tv":
            return {"results": [tv(s) for s in self._hits(self.known_shows, q["query"])]}
        if p == "/search/multi":
            return {"results": [{**rec(m), "media_type": "movie"} for m in self._hits(self.known_movies, q["query"])]
                    + [{**tv(s), "media_type": "tv"} for s in self._hits(self.known_shows, q["query"])]}
        if p == "/search/collection":
            return {"results": [{"id": i, "name": n} for i, (n, _) in self.collections.items() if q["query"].lower().split()[0] in n.lower()]}
        if m := re.fullmatch(r"/collection/(\d+)", p):
            n, parts = self.collections[int(m[1])]
            return {"id": int(m[1]), "name": n, "parts": [rec(self.known_movies[i]) for i in parts]}
        if p in ("/discover/movie", "/trending/movie/week"):
            top = int(q.get("with_runtime.lte") or 999)
            return {"results": [rec(m) for m in self.known_movies.values() if m["tmdbId"] > 40 and m.get("runtime", 100) <= top
                                and (q.get("with_genres") in (None, "") or ("Comedy" in m["genres"]) == ("35" in q["with_genres"].split("|")))]}
        if p in ("/discover/tv", "/trending/tv/week"):
            return {"results": [tv(s) for s in self.known_shows.values() if s["tvdbId"] > 80]}
        if (m := re.fullmatch(r"/movie/(\d+)(/recommendations)?", p)) and int(m[1]) in self.known_movies:
            x = self.known_movies[int(m[1])]
            if m[2]:
                return {"results": [rec(y) for y in self.known_movies.values() if y["tmdbId"] > 40]}
            return {**rec(x), "original_language": "de", "runtime": x.get("runtime"), "belongs_to_collection": None}
        if m := re.fullmatch(r"/tv/(\d+)(/external_ids|/recommendations|/season/\d+)?", p):
            s = shows.get(int(m[1]))
            if not s:
                return None
            if m[2] == "/external_ids":
                return {"tvdb_id": s["tvdbId"]}
            if m[2]:
                return {"results": [], "episodes": []}
            return {**tv(s), "original_language": "de", "seasons": [{"season_number": n, "episode_count": len(v)} for n, v in s["plan"].items()]}
        if m := re.fullmatch(r"/find/(\d+)", p):
            s = self.known_shows.get(int(m[1]))
            return {"tv_results": [tv(s)] if s else []}
        return {"results": []}


class FakeAI:
    """Answers with what the test (or the demo) prepared: a list of replies or a function (system, prompt) -> text."""

    name, model = "openai", "gpt-6-luna"

    def __init__(self, answer=None):
        self.answer, self.asked = answer, []

    async def complete(self, system, history, tools):
        self.asked.append((system, history[-1].text))
        out = self.answer(system, history[-1].text) if callable(self.answer) else self.answer.pop(0) if self.answer else "{}"
        return Turn("assistant", text=out, usage={"input": 100, "output": 10})


def config(data_dir, **kw) -> Config:
    base = dict(data_dir=str(data_dir), sabnzbd_url="http://sab", sabnzbd_api_key="k", tmdb_api_key="k", plex_url="http://plex:32400",
                chaptarr=ArrConfig("http://chaptarr", "k"), indexer_url="http://ix1", indexer_api_key="eins", update_repo="")
    base.update(kw)
    return Config("1:x", base.pop("admin_id", 1), {2}, LLMConfig("openai", "gpt-6-luna", "k"), ArrConfig("http://radarr", "k"), ArrConfig("http://sonarr", "k"), **base)


class Phone:
    """A front end that only remembers what it was told."""

    name = "test"

    def __init__(self):
        self.said, self.boxes, self.sent_files = [], [], []

    def reaches(self, uid):
        return True

    async def send(self, uid, text, rows, style):
        self.said.append((uid, text, rows))

    async def files(self, uid, files):
        self.sent_files.append((uid, files))

    async def outbox(self, uid, items):
        self.boxes.append((uid, items))
