"""Comparison with Plex and Jellyfin: what is found, what may happen by itself, replacing without a gap."""

from datetime import timedelta

import pytest

from arrbot.core import compare as cmp
from arrbot.core.compare import DOUBLE, DOUBT, FOREIGN, HIDDEN, LANGUAGE, OK, RES
from arrbot.core.state import utcnow

from .fakeworld import release
from .webworld import ADMIN, LENA, Web

JELLY = {"jellyfin_url": "http://jelly", "jellyfin_api_key": "jf-key"}


def by_title(c):
    return {r.title: r for r in c.rows()}


@pytest.fixture
def go(tmp_path, monkeypatch):
    def run(fn, plex=True, **cfg):
        async def inner(w):
            if plex:
                w.link_plex()
            await fn(w)

        Web(tmp_path, monkeypatch, **cfg).run(inner)

    return run


def test_findings(go):
    async def t(w):
        c = w.hub.compare
        c.options = {**c.options, "rescan": False, "language": False}
        assert await c.run() == ""
        r = by_title(c)
        assert {k: v.code for k, v in r.items() if v.code != OK} == {
            "Frisch geladen": HIDDEN, "Kalter Hafen": LANGUAGE, "Stille Wasser": DOUBT, "Windstille": RES, "Alte Fähre": FOREIGN,
            "Sand im Getriebe": DOUBLE, "Zweite Reihe": DOUBT}
        assert r["Kalter Hafen"].want == "1080p, Deutsch" and r["Kalter Hafen"].shown == "1080p, Englisch"
        assert r["Zweite Reihe"].detail == "alle Folgen"
        assert not w.world.sections_refreshed and not w.world.commands
        n = len([x for x in w.world.calls if x[0] == "plex" and "/metadata/" in x[2]])
        await c.run()  # the audio tracks are remembered
        assert len([x for x in w.world.calls if x[0] == "plex" and "/metadata/" in x[2]]) == n

    go(t)


def test_jellyfin_alone_says_the_same(go):
    async def t(w):
        c = w.hub.compare
        c.options = {**c.options, "rescan": False, "language": False}
        assert await c.run() == ""
        r = by_title(c)
        assert (r["Kalter Hafen"].code, r["Windstille"].code, r["Alte Fähre"].code, r["Sand im Getriebe"].code, r["Zweite Reihe"].code,
                r["Frisch geladen"].code, r["Hafenlichter"].code) == (LANGUAGE, RES, FOREIGN, DOUBLE, DOUBT, HIDDEN, OK)

    go(t, plex=False, **JELLY)


def test_rescan_makes_it_visible(go):
    async def t(w):
        c = w.hub.compare
        await c.run()
        assert w.world.scans == [("plex", "/data/movies/Frisch geladen (2024)")] and c.due  # only the folder; looks again soon
        assert not w.world.sections_refreshed
        await c.run()
        assert by_title(c)["Frisch geladen"].code == OK

    go(t)


def test_rescan_gives_up(go):
    async def t(w):
        w.world.scan_works = False
        c = w.hub.compare
        for _ in range(5):
            await c.run()
        assert len(w.world.scans) == cmp.RESCANS - 1 and w.world.sections_refreshed == 2  # in the end both libraries once
        assert "Kennt der Medienserver diesen Ordner" in c.state("movie:19", HIDDEN)["note"]

    go(t)


def test_a_silent_server_changes_nothing(go):
    async def t(w):
        c = w.hub.compare
        await c.run()
        before, n = c.rows(), w.world.sections_refreshed
        w.world.down.add("plex")
        assert "Plex" in await c.run()
        assert c.rows() == before and w.world.sections_refreshed == n
        w.world.down.clear()
        w.world.on_server = {"movie": {}, "series": {}}
        assert "keinen einzigen Titel" in await c.run() and c.rows() == before

    go(t)


def german(w, title="Kalter.Hafen.2020.German.1080p.WEB"):
    i = w.world.ids["Kalter Hafen"]
    w.world.releases[("radarr", i)] = [release("Kalter.Hafen.2020.1080p.WEB", langs=("English",)), release(title, why=["Existing file meets cutoff"]),
                                       release("Kalter.Hafen.2020.German.2160p.WEB", 2160)]
    return i


def test_language_replaced_without_a_gap(go):
    async def t(w):
        c, i = w.hub.compare, german(w)
        old = w.world.movies[i]["movieFile"]["id"]
        await c.run()
        assert list(c.swaps()) == ["movie:18"] and w.world.slots[0]["filename"] == "Kalter.Hafen.2020.German.1080p.WEB"  # not the 4K one
        assert not w.world.deleted  # nothing is deleted before the new one is there
        w.world.stuck = "Not an upgrade for existing movie file"
        await c.follow()
        w.world.step(50)
        await c.follow()
        assert w.world.movies[i]["movieFile"]["id"] == old
        w.world.step()
        await c.follow()  # stuck: imported by hand, over the old file
        await c.follow()
        assert not c.swaps() and w.world.movies[i]["movieFile"]["id"] != old
        await c.run()
        assert by_title(c)["Kalter Hafen"].code == OK

    go(t)


def test_failed_download_keeps_the_old_file(go):
    async def t(w):
        c, i = w.hub.compare, german(w)
        await c.run()
        await c.follow()
        w.world.queue["radarr"].clear()
        w.world.slots.clear()
        await c.follow()
        assert c.swaps()  # a moment for Radarr
        s = c.swaps()["movie:18"]
        s.imported = (utcnow() - timedelta(hours=1)).isoformat()
        c._keep(s)
        await c.follow()
        st = c.state("movie:18", LANGUAGE)
        assert not c.swaps() and "alte Datei ist noch da" in st["note"] and "Kalter.Hafen.2020.German.1080p.WEB" in st["bad"]
        assert w.world.movies[i]["hasFile"] and not w.world.deleted
        n = c.used()
        await c.run()
        assert c.used() == n  # not again right away
        text = await c.search(by_title(c)["Kalter Hafen"], by_hand=True)
        assert "keine auf Deutsch" in text  # the broken one is not taken twice

    go(t)


def test_searches_are_limited(go):
    async def t(w):
        c = w.hub.compare
        c.options = {**c.options, "better": True, "max": 1}
        await c.run()
        await c.run()
        assert c.used() == 1 and not [x for x in w.world.commands if x[1]["name"] == "MoviesSearch"]  # language comes first
        c.options = {**c.options, "max": 5}
        await c.run()
        assert [x[1]["movieIds"] for x in w.world.commands if x[1]["name"] == "MoviesSearch"] == [[w.world.ids["Windstille"]]]

    go(t)


def test_no_search_at_the_indexer_limit(go):
    async def t(w):
        w.world.ix["ix1"]["hits"] = 199
        for i in w.hub.indexer.all():
            await w.hub.indexer.test(i)
        c = w.hub.compare
        await c.run()
        assert c.used() == 0 and not [x for x in w.world.calls if x[2].endswith("/release")]

    go(t, indexer_url="http://ix1", indexer_api_key="eins")


def test_adopt(go):
    async def t(w):
        c = w.hub.compare
        w.world.on_server["movie"][99]["folder"] = "Alte Fähre"
        c.options = {**c.options, "adopt": True, "language": False}
        await c.run()
        m = next(m for m in w.world.movies.values() if m["tmdbId"] == 99)
        assert m["hasFile"] and not [x for x in w.world.commands if "Search" in x[1]["name"]]
        await c.run()
        assert by_title(c)["Alte Fähre"].code == OK

    go(t)


def test_adopt_outside_of_the_folder(go):
    async def t(w):
        w.world.unmapped["radarr"] = []
        c = w.hub.compare
        c.options = {**c.options, "adopt": True, "language": False}
        await c.run()
        assert not [m for m in w.world.movies.values() if m["tmdbId"] == 99]
        assert "von Hand importieren" in c.state("movie:99", FOREIGN)["note"]

    go(t)


def test_import_starts_a_comparison(go):
    async def t(w):
        await w.hub.tracker.poll()
        assert w.hub.compare.due is None
        w.world.start("radarr", w.world.movies[w.world.ids["Nordlicht"]], "Nordlicht.2024.German.1080p.WEB")
        w.world.step()
        await w.hub.tracker.poll()
        assert w.hub.compare.due

    go(t)


def test_jellyfin_watched_state(go):
    async def t(w):
        w.hub.servers.link_jelly(ADMIN, "j1", "Admin")
        w.hub.servers.link_jelly(LENA, "j2", "Lena")
        r = await w.hub.media_report(fresh=True)
        assert r.viewers == [ADMIN, LENA] and not r.errors
        assert {t.title for t in r.section("watched")} == {"Windstille", "Nachtfähre", "Der Leuchtturmwärter", "Zweite Reihe", "Winterhafen"}
        w.world.down.add("jelly")
        r = await w.hub.media_report(fresh=True)
        assert r.failed and r.section("unwatched") == [] and r.section("watched") == []  # not sure: nothing to delete

    go(t, plex=False, **JELLY)


def test_page(go):
    async def t(w):
        c = w.hub.compare
        assert (await w.lena.get("/abgleich")).status_code == 403
        assert "Noch nicht verglichen" in (await w.admin.get("/abgleich")).text
        c.options = {**c.options, "rescan": False, "language": False}
        await c.run()
        r = await w.admin.get("/abgleich")
        assert "Kalter Hafen" in r.text and "Alte Fähre" in r.text and "Salz und Eisen" not in r.text
        assert "Kalter Hafen" not in (await w.admin.get("/teil/abgleich?art=fremd")).text
        await w.admin.post("/abgleich/movie/12/lassen")
        assert "Windstille" not in (await w.admin.get("/teil/abgleich")).text and "Windstille" in (await w.admin.get("/teil/abgleich?art=gelassen")).text
        await c.run()
        assert "Windstille" not in (await w.admin.get("/teil/abgleich")).text  # stays that way
        await w.admin.post("/abgleich/movie/17/deutsch")
        await c.run()
        assert by_title(c)["Stille Wasser"].code == OK
        german(w)
        r = await w.admin.post("/abgleich/movie/18")
        assert "Die alte Datei bleibt" in r.text and "movie:18" in c.swaps()
        await w.admin.post("/abgleich-schalter", {"language": "on", "max": "7"})
        assert c.options == {"rescan": False, "language": True, "better": False, "adopt": False, "max": 7}
        r = await w.lena.get(f"/titel/movie/{w.world.ids['Kalter Hafen']}")
        assert "Sprache fehlt" in r.text and "Zum Abgleich" not in r.text
        r = await w.lena.get("/neu/karte/movie/99", hx=True)
        assert "Schon auf Plex" in r.text
        assert "Abgleich (" in (await w.admin.get("/bibliothek")).text

    go(t)


def test_link_jellyfin(go):
    async def t(w):
        assert "Jellyfin verbinden" in (await w.lena.get("/ich")).text
        assert "stimmt nicht" in (await w.lena.post("/ich/jellyfin", {"jname": "Lena", "jpass": "falsch"})).text
        assert "verbunden" in (await w.lena.post("/ich/jellyfin", {"jname": "Lena", "jpass": "geheim"})).text
        assert w.hub.servers.jelly_of(LENA).ident == "j2"
        await w.lena.post("/ich/jellyfin/trennen")
        assert w.hub.servers.jelly_of(LENA) is None

    go(t, plex=False, **JELLY)
