"""🤖 Autopilot, direct indexer search and quiet admin notices (offline)."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx

from arrbot.core import autopilot
from arrbot.sources import newznab
from arrbot.sources.arr import ArrError, Radarr, Sonarr
from arrbot.core.autopilot import Autopilot
from arrbot.config import ArrConfig
from arrbot.core.inbox import Inbox
from arrbot.sources.newznab import Newznab
from arrbot.sources.sabnzbd import SABnzbd
from arrbot.core.state import Store, utcnow
from arrbot.ai.tools import ToolRunner
from arrbot.core.tracker import Tracker

from .test_books import CHAT, setup as book_setup

GB = 2**30


def xml(*items):
    rows = "".join(
        f'<item><title>{t}</title><guid>{g}</guid><enclosure url="http://ix/get/{g}" length="{size}"/>'
        f'<newznab:attr name="category" value="{cat}"/></item>' for t, g, size, cat in items)
    return ('<rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>'
            f"{rows}</channel></rss>")


class World:
    """Radarr/Sonarr, SABnzbd and an indexer in one."""

    def __init__(self):
        self.movie = {"id": 7, "title": "The Wave", "originalTitle": "Die Welle", "year": 2008, "tmdbId": 1,
                      "imdbId": "tt1063669", "monitored": True, "hasFile": False, "isAvailable": True,
                      "qualityProfileId": 1}
        self.series = {"id": 3, "title": "Dark", "year": 2017, "tvdbId": 334824, "monitored": True, "qualityProfileId": 1}
        self.episodes, self.releases, self.queue, self.manual = [], [], [], []
        self.profile = {"id": 1, "name": "1080p", "items": [
            {"quality": {"resolution": r}, "allowed": True} for r in (720, 1080)]}
        self.grabbed, self.commands, self.deleted, self.added, self.queries = [], [], [], [], []
        self.nzbs, self.sab_history, self.grab_ok, self.slots = {}, [], True, []

    def arr(self, req):
        p, m = req.url.path.removeprefix("/api/v3"), req.method
        body = json.loads(req.content) if req.content else None
        if m == "POST" and p == "/release":
            if not self.grab_ok:
                return httpx.Response(500, json={"message": "nope"})
            self.grabbed.append(body["guid"])
        if m == "POST" and p == "/command":
            self.commands.append(body)
        if m == "DELETE":
            self.deleted.append((p, dict(req.url.params)))
        out = {"/movie/7": self.movie, "/series/3": self.series, "/episode": self.episodes, "/release": self.releases,
               "/queue": {"records": self.queue}, "/qualityprofile": [self.profile], "/manualimport": self.manual,
               "/downloadclient": [{"enable": True, "implementation": "Sabnzbd", "fields": [
                   {"name": "movieCategory", "value": "movies"}, {"name": "movieImportedCategory", "value": "x"}]}],
               }.get(p, {})
        return httpx.Response(200, json=out)

    def sab(self, req):
        form = dict(httpx.QueryParams(req.content.decode())) if req.method == "POST" else dict(req.url.params)
        if form["mode"] == "addurl":
            self.added.append(form)
            return httpx.Response(200, json={"status": True, "nzo_ids": [f"nzo{len(self.added)}"]})
        if form["mode"] == "history":
            return httpx.Response(200, json={"history": {"slots": self.sab_history}})
        return httpx.Response(200, json={"queue": {"slots": self.slots, "kbpersec": "20480"}})

    def indexer(self, req):
        q = dict(req.url.params)
        assert q.pop("apikey") == "geheim"
        self.queries.append(q)
        return httpx.Response(200, text=xml(*self.nzbs.get(q["t"], [])))

    def pilot(self, tmp_path):
        T = httpx.MockTransport
        self.store = Store(str(tmp_path))
        r = Radarr(ArrConfig("http://r", "k"), transport=T(self.arr))
        s = Sonarr(ArrConfig("http://s", "k"), transport=T(self.arr))
        a = Autopilot(self.store, r, s, SABnzbd("http://sab", "k", transport=T(self.sab)),
                      Newznab("http://ix", "geheim", transport=T(self.indexer)))
        self.said, self.nothing, self.problems = [], [], {}

        async def tell(t, text, kind):
            self.said.append(text)

        async def nothing(t, res):
            self.nothing.append(res)

        a.tell, a.nothing, a.problem = tell, nothing, self.problems.__setitem__
        a.solved = lambda k: self.problems.pop(k, None)
        return a


def rel(title, res=1080, langs=("German",), why=(), size=8 * GB, **kw):
    return {"guid": title, "indexerId": 1, "title": title, "size": size, "rejected": bool(why), "rejections": list(why),
            "quality": {"quality": {"name": f"WEBDL-{res}p", "resolution": res}},
            "languages": [{"name": x} for x in langs], **kw}


def go(pilot, t):
    t.next_try = utcnow().isoformat()
    asyncio.run(pilot.round())


# ---- release names -------------------------------------------------------------------------------------
def test_names_match_only_the_wanted_title():
    m = newznab.match_movie
    assert m("Die.Welle.2008.German.1080p.BluRay.x264-GRP", ["The Wave", "Die Welle"], 2008)
    assert m("Fuer.Immer.German.DL.1080p.WEB.h264-GRP", ["Für immer"], 2020)  # no year in the name
    assert m("Blade.Runner.2049.2017.German.1080p-GRP", ["Blade Runner 2049"], 2017)
    assert not m("Dune.Part.Two.2024.German.1080p-GRP", ["Dune"], 2021)
    assert not m("Alien.Romulus.German.1080p-GRP", ["Alien"], 1979)
    assert not m("Alien.1992.German.1080p-GRP", ["Alien"], 1979)
    s = newznab.match_series
    assert s("Dark.S01E02.German.1080p.WEB-GRP", ["Dark"]) == (1, {2})
    assert s("Dark.S01.German.1080p.WEB-GRP", ["Dark"]) == (1, set())
    assert s("Dark.S01E01-E03.German.1080p-GRP", ["Dark"]) == (1, {1, 2, 3})
    assert s("Dark.S01-S03.German.1080p-GRP", ["Dark"]) is None
    assert s("Dark.Matter.S01E02.German.1080p-GRP", ["Dark"]) is None
    assert newznab.match_book("Frank.Schaetzing.-.Der.Schwarm.German.EPUB", "Der Schwarm: Roman", "Frank Schätzing")
    assert not newznab.match_book("Frank.Schaetzing.Der.Schwarm.Hoerbuch.MP3", "Der Schwarm", "Frank Schätzing")


def test_language_cam_and_job_name():
    assert newznab.is_german("X.2020.German.DL.1080p") and not newznab.is_german("X.2020.German.Subbed.1080p")
    assert newznab.is_cam("X.2026.German.LD.TS.1080p-GRP") and not newznab.is_cam("Cam.2018.German.1080p.WEB-GRP")
    assert newznab.clean_name("The Wave.2008", "Die.Welle.2008.German.1080p-GRP") == "The.Wave.2008.German.1080p-GRP"
    assert newznab.clean_name("Dark.S01E02", "Dark.S01E02.German.1080p-GRP") == "Dark.S01E02.German.1080p-GRP"
    assert newznab.book_name("Frank Schätzing", "Limit: Roman", "x.epub") == "Frank Schätzing - Limit Roman EPUB"


# ---- movies ----------------------------------------------------------------------------------------------
def test_german_release_outside_the_profile_is_loaded_without_asking(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    w.releases = [rel("Die.Welle.2008.German.TS.720p", 720, why=["not wanted in profile"]),
                  rel("Die.Welle.2008.German.2160p", 2160, why=["not wanted in profile"]),
                  rel("The.Wave.2008.1080p", langs=("English",), why=["Custom Formats score below minimum"]),
                  rel("Die.Welle.2008.German.576p", 576, why=["DVD is not wanted in profile"], size=2 * GB)]
    go(p, w.store.track("radarr", 7, "Die Welle (2008)", 42))
    assert w.grabbed == ["Die.Welle.2008.German.576p"] and w.queries == [] and w.nothing == []


def test_direct_search_finds_it_and_a_failed_download_is_replaced(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    w.nzbs = {"search": [("Die.Welle.2008.German.1080p.BluRay-A", "a", 9 * GB, 2040),
                         ("Die.Welle.2008.German.720p.BluRay-B", "b", 4 * GB, 2040),
                         ("Die.Welle.2008.German.1080p.Spiel", "c", 9 * GB, 4050),
                         ("Die.Welle.2008.1080p.BluRay-E", "e", 9 * GB, 2040)]}
    t = w.store.track("radarr", 7, "Die Welle (2008)", 42)
    go(p, t)
    assert w.queries[0]["t"] == "movie" and w.queries[0]["imdbid"] == "1063669"
    assert w.added[0]["name"] == "http://ix/get/a" and w.added[0]["cat"] == "movies"
    assert w.added[0]["nzbname"] == "The.Wave.2008.German.1080p.BluRay-A"  # Radarr's title: it can import it
    assert len(w.said) == 1 and "Download gestartet: Die Welle" in w.said[0]
    w.sab_history = [{"nzo_id": "nzo1", "status": "Failed"}]
    asyncio.run(p.round())
    assert [a["name"][-1] for a in w.added] == ["a", "b"] and Store(str(tmp_path)).state.tracked["radarr:7"].tried == ["a", "b"]


def test_nothing_is_told_once_and_tried_again_later(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    w.releases = [rel("The.Wave.2008.1080p", langs=("English",), why=["Language is not wanted"])]
    t = w.store.track("radarr", 7, "Die Welle (2008)", 42)
    go(p, t)
    assert w.grabbed == [] and len(w.nothing) == 1 and len(w.nothing[0].releases) == 1
    assert timedelta(minutes=25) < datetime.fromisoformat(t.next_try) - utcnow() <= timedelta(minutes=30)
    go(p, t)
    assert len(w.nothing) == 1 and t.tries == 2


def test_unreleased_movie_is_not_searched(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    w.movie |= {"isAvailable": False, "digitalRelease": "2099-05-01T00:00:00Z"}
    w.releases = [rel("The.Wave.2099.German.1080p.FAKE", why=["not wanted in profile"])]
    go(p, w.store.track("radarr", 7, "X", 42))
    assert w.grabbed == [] and w.added == [] and (w.nothing[0].status, w.nothing[0].note) == ("early", "2099-05-01")


def test_english_only_profile_never_loads_german(tmp_path):
    prof = {"formatItems": [{"name": "Sprache: Englisch", "score": 1000}, {"name": "Sprache: Deutsch", "score": -10000}],
            "minFormatScore": 1000}
    assert not autopilot.wants_german(prof) and autopilot.wants_german({}) and autopilot.wants_german(
        {"formatItems": [{"name": "German DL", "score": 500}, {"name": "English", "score": 10}], "minFormatScore": 100})
    w = World()
    w.profile |= prof
    p = w.pilot(tmp_path)
    w.releases = [rel("Die.Welle.2008.German.1080p", why=["Custom Formats score below minimum"])]
    w.nzbs = {"movie": [("Die.Welle.2008.German.1080p-A", "a", 9 * GB, 2040), ("The.Wave.2008.1080p.BluRay-E", "e", 9 * GB, 2040)]}
    go(p, w.store.track("radarr", 7, "The Wave (2008)", 42))
    assert w.grabbed == [] and [a["name"][-1] for a in w.added] == ["e"]


def test_ai_only_picks_from_checked_releases(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    w.nzbs = {"search": [("Welle.Die.Gansel.German.1080p-A", "a", 9 * GB, 2040), ("Ganz.Anderer.German.1080p-B", "b", 9 * GB, 2040)]}
    asked = []

    async def judge(chat, q):
        asked.append(q)
        return "[1]"

    p.judge = judge
    go(p, w.store.track("radarr", 7, "Die Welle (2008)", 42))
    assert "1. Welle.Die.Gansel" in asked[0] and [a["name"][-1] for a in w.added] == ["a"]


# ---- series ------------------------------------------------------------------------------------------------
def ep(n, has=False):
    return {"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": has,
            "airDateUtc": "2020-01-01T00:00:00Z"}


def test_series_pack_or_single_episodes(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    w.episodes = [ep(1), ep(2), ep(3), ep(4)]
    why = ["not wanted in profile"]
    pack = rel("Dark.S01.German.720p", 720, why=why, size=12 * GB, seasonNumber=1, fullSeason=True)
    one = [rel(f"Dark.S01E0{n}.German.1080p", why=why, size=3 * GB, seasonNumber=1, episodeNumbers=[n]) for n in (1, 2, 3)]
    w.releases = [pack, *one]
    t = w.store.track("sonarr", 3, "Dark", 42)
    go(p, t)
    assert w.grabbed == ["Dark.S01.German.720p"]
    w.grabbed.clear()
    w.episodes = [ep(1, True), ep(2), ep(3, True), ep(4, True)]
    go(p, t)
    assert w.grabbed == ["Dark.S01E02.German.1080p"]
    w.episodes = [ep(n, True) for n in range(1, 5)]
    go(p, t)
    assert w.nothing == [] and datetime.fromisoformat(t.next_try) > utcnow() + timedelta(hours=23)


def test_missing_episode_comes_from_the_indexer_and_counts_as_job(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    p._cats["Sonarr"] = "tv"
    w.episodes = [ep(1, True), ep(2)]
    w.nzbs = {"tvsearch": [("Dark.S01E02.German.1080p.WEB-A", "a", 2 * GB, 5040), ("Dark.S02E02.German.1080p.WEB-B", "b", 2 * GB, 5040)]}
    t = w.store.track("sonarr", 3, "Dark", 42)
    go(p, t)
    assert [a["nzbname"] for a in w.added] == ["Dark.S01E02.German.1080p.WEB-A"]
    assert t.job["grabbed"] == ["S01E02"] and t.direct[0]["ids"] == [102]
    go(p, t)
    assert len(w.added) == 1  # on its way: not loaded twice


# ---- stuck imports ----------------------------------------------------------------------------------------
def test_stuck_import_is_done_by_hand_then_replaced(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    t = w.store.track("radarr", 7, "Die Welle (2008)", 42)
    t.next_try = autopilot.NEVER
    w.queue = [{"id": 5, "movieId": 7, "downloadId": "D", "trackedDownloadState": "importBlocked",
                "statusMessages": [{"messages": ["Movie title mismatch"]}]}]
    w.manual = [{"path": "/d/sample.mkv", "size": 1}, {"path": "/d/film.mkv", "size": 9 * GB, "quality": {"q": 1}}]
    seen = w.store.state.queue_notified
    old = (utcnow() - timedelta(minutes=20)).isoformat()
    asyncio.run(p.round())
    assert w.commands == []  # give the import a moment
    seen["stuck|D"] = old
    asyncio.run(p.round())
    assert w.commands[0]["name"] == "ManualImport"
    assert w.commands[0]["files"] == [{"movieId": 7, "path": "/d/film.mkv", "quality": {"q": 1}, "downloadId": "D"}]
    asyncio.run(p.round())
    assert w.deleted == [] and len(w.commands) == 1
    seen["import|D"] = old
    asyncio.run(p.round())
    assert w.deleted[0][0] == "/queue/5" and w.deleted[0][1]["blocklist"] == "true"
    # Wrong paths or rights: another download would not help, so nothing is thrown away
    w.queue[0] |= {"downloadId": "E", "statusMessages": [{"messages": ["Access to the path is denied"]}]}
    seen["stuck|E"] = old
    asyncio.run(p.round())
    assert len(w.deleted) == 1 and "denied" in w.problems["wish:radarr:7"]


def test_tracker_is_quiet_about_failures(tmp_path):
    w = World()
    p = w.pilot(tmp_path)
    sent = []

    async def send(chat, text, kb=None):
        sent.append(text)

    tr = Tracker(p.radarr, None, w.store, send, 30, 30, pilot=p)
    t = w.store.track("radarr", 7, "Die Welle (2008)", 42)
    t.added_at = (utcnow() - timedelta(hours=2)).isoformat()
    w.store.state.cursors["radarr"] = (utcnow() - timedelta(minutes=5)).isoformat()
    w.queue = [{"movieId": 7, "downloadId": "D", "trackedDownloadState": "importBlocked"}]

    async def history(_):
        return [{"id": 1, "movieId": 7, "eventType": "downloadFailed", "date": utcnow().isoformat()}]

    p.radarr.history_since = history
    asyncio.run(tr.poll())
    assert sent == [] and t.grabbed is False and datetime.fromisoformat(t.next_try) < utcnow() + timedelta(minutes=4)


# ---- indexer errors, wishes while Radarr is down, inbox -----------------------------------------------------
def test_indexer_limit_pauses_and_never_shows_the_key():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError(f"failed {req.url}")
        return httpx.Response(200, text='<error code="500" description="Request limit reached"/>')

    ix = Newznab("http://ix/api", "geheim", transport=httpx.MockTransport(handler))
    for _ in range(3):
        try:
            asyncio.run(ix.caps())
            raise AssertionError
        except newznab.IndexerError as e:
            assert "geheim" not in str(e)
    assert len(calls) == 2 and not ix.available()


def test_wish_survives_an_outage(tmp_path):
    from .test_bot import FakeArr

    fake, down = FakeArr(), [True]

    def handler(req):
        if down[0]:
            raise httpx.ConnectError("weg")
        return fake.handler(req)

    tools = ToolRunner(Radarr(ArrConfig("http://r", "k"), transport=httpx.MockTransport(handler)), None,
                       Store(str(tmp_path)), "released")
    tools.autopilot = object()
    from arrbot.ai.tools import Candidate
    flow = asyncio.run(tools._start_flow(42, Candidate("movie", 693134, "Dune 2", 2024)))
    assert "habe ich mir gemerkt" in flow.step.text and len(Store(str(tmp_path)).state.waiting) == 1
    assert asyncio.run(tools.retry_waiting()) == []
    down[0] = False
    out = asyncio.run(tools.retry_waiting())
    assert out[0][0] == 42 and "ist jetzt hinzugefügt" in out[0][1] and fake.movies[7]
    assert tools.store.state.waiting == []


def test_inbox_collects_forgets_solved_and_does_not_repeat(tmp_path):
    box = Inbox(str(tmp_path))
    box.add("a", "<b>Radarr</b>: kaputt")
    box.add("b", "schon wieder gut")
    box.resolve("b")
    text = Inbox(str(tmp_path)).take()
    assert "• Radarr: kaputt" in text and "wieder gut" not in text
    box = Inbox(str(tmp_path))
    box.add("a", "Radarr: kaputt")
    assert box.take() is None
    later = datetime.now(timezone.utc) + timedelta(days=8)
    box.add("a", "Radarr: kaputt", now=later)
    assert "kaputt" in box.take(now=later)


# ---- books ---------------------------------------------------------------------------------------------------
def test_book_is_loaded_directly_when_chaptarr_finds_nothing(tmp_path):
    tools, _, _ = book_setup(tmp_path)
    w = World()
    tools.autopilot = w.pilot(tmp_path / "p")
    tools.autopilot._cats["Chaptarr"] = "books"
    w.nzbs = {"search": [("Frank.Schaetzing.Der.Schwarm.Hoerbuch.MP3", "x", 10**8, 3030),
                         ("Frank.Schaetzing.-.Der.Schwarm.German.EPUB", "a", 10**6, 7020)]}
    real = tools.chaptarr._req

    async def req(method, path, **kw):
        if path == "/book/11":
            return {"id": 11, "title": "Der Schwarm", "author": {"authorName": "Frank Schätzing"}}
        if path == "/release":
            raise ArrError("Suche ging nicht")
        return {"records": []} if path == "/queue" else await real(method, path, **kw)

    tools.chaptarr._req = req
    tools.books.add(11, CHAT, "Der Schwarm – Frank Schätzing")
    asyncio.run(tools.book_pilot())
    assert w.added == []  # Chaptarr gets three minutes first
    p = tools.books.items[0]
    p.next_try = utcnow().isoformat()
    asyncio.run(tools.book_pilot())
    assert w.added[0]["cat"] == "books" and w.added[0]["nzbname"] == "Frank Schätzing - Der Schwarm EPUB"
    assert p.nzo == "nzo1" and tools._follow()[0] == {11: "nzo1"}


def test_check_warns_when_the_indexer_gives_nothing_usable():
    item = ('<item><title>Matrix.1999.German.1080p</title><link>https://ix/1</link>'
            '<attr name="password" value="{}"/></item>')

    def text(body):
        ix = newznab.Newznab("https://ix", "k", httpx.MockTransport(
            lambda r: httpx.Response(200, text=f"<rss><channel>{body}</channel></rss>")))
        return asyncio.run(ix.caps())

    assert text(item.format(0)).endswith("✅") and "per ID 1 Treffer" in text(item.format(0))
    assert "⚠️" in text("")
    assert "+1 mit Passwort" in text(item.format(1)) and "✅" not in text(item.format(1))


def test_unreachable_root_folder_is_not_used():
    from arrbot.sources.arr import Sonarr
    from arrbot.config import ArrConfig
    svc = Sonarr(ArrConfig(url="http://s", api_key="k"))

    async def req(*a, **k):
        return [{"path": "/alt", "accessible": False}, {"path": "/tv", "accessible": True}]
    svc._req = req
    assert asyncio.run(svc.root_folder()) == "/tv"
