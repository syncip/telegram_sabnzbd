"""A finished download that Plex and Jellyfin do not show is entered there, only its folder is read."""

from datetime import timedelta

import pytest

from arrbot.core.arrival import Arrival, join, under
from arrbot.core.state import utcnow

from .webworld import ADMIN, Web

JELLY = {"jellyfin_url": "http://jelly", "jellyfin_api_key": "jf-key"}


@pytest.fixture
def go(tmp_path, monkeypatch):
    def run(fn, plex=True, **cfg):
        async def inner(w):
            if plex:
                w.link_plex()
            w.world.hides_new = True
            await w.hub.tracker.poll()
            await fn(w)

        Web(tmp_path, monkeypatch, **cfg).run(inner)

    return run


async def later(w):
    """The next look is due."""
    a = w.hub.arrival
    rows = a.waiting()
    for x in rows:
        x.next = (utcnow() - timedelta(seconds=1)).isoformat()
    a._save(rows)
    await a.tick()


async def load(w, title, app="radarr", eps=()):
    lib = w.world.movies if app == "radarr" else w.world.shows
    w.world.start(app, lib[w.world.ids[title]], title, eps)
    w.world.step()
    await w.hub.tracker.poll()


def test_paths():
    assert under("/data/movies/X (2020)", "/data/movies/") == ["X (2020)"] and under("/movies/X", "/data/movies") is None
    assert join("/data/Filme/", ["X"]) == "/data/Filme/X" and join("D:\\Filme", ["X"]) == "D:\\Filme\\X"


@pytest.mark.parametrize("path, roots, want", [
    ("/data/movies/X", ["/data/movies", "/data/4k"], ["/data/movies/X"]),  # both call it the same
    ("/movies/X", ["/mnt/user/media/movies", "/mnt/user/media/4k"], ["/mnt/user/media/movies/X"]),  # the library of the same name
    ("/data/media/movies/X", ["/media/movies"], ["/media/movies/X"]),
    ("/movies/X", ["/a/Filme", "/b/Kino"], ["/a/Filme/X", "/b/Kino/X"])])  # no idea: try both
def test_the_folder_as_the_server_calls_it(tmp_path, path, roots, want):
    from arrbot.core.db import Database
    db = Database(str(tmp_path))
    a = Arrival(db, None, None, None, lambda: True)
    assert a.folders("Plex", "radarr", path, roots) == want
    db.close()


def test_a_film_is_entered(go):
    async def t(w):
        w.hub.store.track("radarr", w.world.ids["Rote Erde"], "Rote Erde", ADMIN)
        await load(w, "Rote Erde")
        assert "wird in Plex und Jellyfin geprüft" in (await w.admin.get("/downloads")).text
        assert [x.title for x in w.hub.arrival.waiting()] == ["Rote Erde"] and not w.world.scans  # a minute first
        await w.hub.arrival.tick()
        assert not w.world.scans
        await later(w)
        assert sorted(w.world.scans) == [("jelly", "/data/movies/Rote Erde (2016)"), ("plex", "/data/movies/Rote Erde (2016)")]
        assert not w.world.sections_refreshed and w.hub.arrival.waiting()
        await later(w)
        assert not w.hub.arrival.waiting() and len(w.world.scans) == 2
        assert "in Plex und Jellyfin zu sehen" in (await w.admin.get("/downloads")).text
        assert "In Plex und Jellyfin zu sehen" in [e["text"] for e in w.hub.db.events(f"radarr:{w.world.ids['Rote Erde']}")]

    go(t, **JELLY)


def test_seen_by_itself_needs_nothing(go):
    async def t(w):
        w.world.hides_new = False
        await load(w, "Rote Erde")
        await later(w)
        assert not w.world.scans and not w.hub.arrival.waiting()

    go(t, **JELLY)


def test_only_the_server_that_lacks_it(go):
    async def t(w):
        await load(w, "Rote Erde")
        w.world.hidden.discard(("plex", 21))
        await later(w)
        assert w.world.scans == [("jelly", "/data/movies/Rote Erde (2016)")]

    go(t, **JELLY)


def test_new_episodes_of_a_known_show(go):
    async def t(w):
        eps = [e for e in w.world.eps[w.world.ids["Hafenlichter"]] if not e["hasFile"]]
        await load(w, "Hafenlichter", "sonarr", eps[:1])
        await later(w)
        assert w.world.scans == [("jelly", "/data/tv/Hafenlichter")]
        await later(w)
        assert not w.hub.arrival.waiting()

    go(t, plex=False, **JELLY)


def test_learned_from_what_both_know(go):
    async def t(w):
        w.world.locations["movie"] = ["/share/Alt", "/share/Kino"]
        real = w.world._place
        w.world._place = lambda key, n: real(key, n).replace("/share/Alt/", "/share/Kino/")
        c = w.hub.compare
        c.options = {**c.options, "language": False, "rescan": False}
        await c.run()
        assert w.hub.db.get("arrival_paths")["Plex|radarr|movies"] == "/share/Kino"
        c.options = {**c.options, "rescan": True}
        await load(w, "Rote Erde")
        await later(w)
        assert {p for _, p in w.world.scans} == {"/share/Kino/Rote Erde (2016)"}

    go(t, **JELLY)


def test_an_old_file_under_the_title_is_not_enough(go):
    """A better version replaced the file: the server still shows the old one."""
    async def t(w):
        m = w.world.movies[w.world.ids["Windstille"]]
        old = w.world._place(12, 0)
        real = w.world._place
        w.world._place = lambda key, n: old if key == 12 else real(key, n)
        m["movieFile"]["relativePath"] = "Windstille.1080p.mkv"
        w.hub.arrival.imported("radarr", m["id"], "Windstille")
        await later(w)
        assert ("jelly", "/data/movies/Windstille (2019)") in w.world.scans

    go(t, **JELLY)


def test_in_the_end_the_admin_hears_of_it(go):
    async def t(w):
        w.world.scan_works = False
        await load(w, "Rote Erde")
        for _ in range(6):
            await later(w)
        assert len(w.world.scans) == 2 and w.world.sections_refreshed == 1  # twice the folder, once everything
        assert not w.hub.arrival.waiting() and any("nicht zu sehen" in x["text"] for x in w.hub.inbox.items.values())

    go(t, plex=False, **JELLY)


def test_a_server_that_is_off_is_asked_again(go):
    async def t(w):
        await load(w, "Rote Erde")
        w.world.down.add("jelly")
        await later(w)
        assert w.hub.arrival.waiting()[0].tries == 0
        w.world.down.clear()
        await later(w)
        assert w.world.scans

    go(t, plex=False, **JELLY)


def test_switched_off(go):
    async def t(w):
        w.hub.compare.options = {**w.hub.compare.options, "rescan": False}
        await load(w, "Rote Erde")
        assert not w.hub.arrival.waiting()

    go(t, **JELLY)


def test_the_comparison_reads_only_the_folder(go):
    async def t(w):
        await w.hub.compare.run()
        assert ("plex", "/data/movies/Frisch geladen (2024)") in w.world.scans and not w.world.sections_refreshed

    go(t)
