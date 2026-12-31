"""Which wishes are done already, which seasons were asked for, closing and deleting many at once, books from Chaptarr."""

import pytest

from arrbot.core import wishcheck as wc
from arrbot.core.compare import Want
from arrbot.core.servers import File

from .fakeworld import iso
from .webworld import ADMIN, LENA, Web

DE = ["German"]


@pytest.fixture
def go(tmp_path, monkeypatch):
    def run(fn, **cfg):
        async def inner(w):
            w.link_plex()
            await fn(w)

        Web(tmp_path, monkeypatch, **cfg).run(inner)

    return run


def on_plex(w, tmdb, res=1080, langs=("German",)):
    w.world.on_server["movie"][tmdb] = {"res": res, "langs": list(langs), "seen": {}, "added": 1, "copies": 1, "jelly": True}


async def check(w):
    await w.hub.wishcheck.run()
    assert not w.hub.wishcheck.last["error"], w.hub.wishcheck.last
    return {v.title: v for v in w.hub.wishcheck.rows()}


def eps(w, title, season):
    return [e for e in w.world.eps[w.world.ids[title]] if e["seasonNumber"] == season]


@pytest.mark.parametrize("files, state", [
    ([File(1080, DE, "")], wc.DONE), ([File(2160, ["German", "English"], "")], wc.DONE), ([File(720, DE, "")], wc.LESS),
    ([File(480, DE, "")], wc.OPEN), ([File(1080, ["English"], "")], wc.OPEN), ([File(1080, None, "")], wc.DOUBT), ([File(0, DE, "")], wc.DOUBT),
    ([File(720, DE, ""), File(1080, ["English"], "")], wc.LESS), ([], wc.OPEN)])
def test_better_is_fine(files, state):
    assert wc.judge(files, Want(DE, 1080, 1080, "1080p, Deutsch", 720))[0] == state


def test_seasons_in_words():
    assert [wc.seasons_text(x) for x in ([1], [1, 2], [1, 2, 3, 5])] == ["Staffel 1", "Staffel 1, 2", "Staffel 1 bis 3, 5"]


def test_movies(go):
    async def t(w):
        on_plex(w, 20, 2160)  # better than asked for
        on_plex(w, 21, 1080, ("English",))
        r = await check(w)
        assert r["Das letzte Stellwerk"].state == wc.DONE and "4K, Deutsch" in r["Das letzte Stellwerk"].text
        assert r["Rote Erde"].state == wc.OPEN and "nur 1080p, Englisch" in r["Rote Erde"].text
        assert r["Nordlicht"].state == wc.OPEN and r["Kaltes Wasser"].text == "Noch nicht erschienen."
        assert "Windstille" not in r  # is there, nobody waits for it

    go(t)


def test_closing_ends_the_search_and_nothing_else(go):
    async def t(w):
        i = w.world.ids["Das letzte Stellwerk"]
        w.hub.store.track("radarr", i, "Das letzte Stellwerk", LENA)
        on_plex(w, 20)
        await check(w)
        r = await w.lena.get("/wuensche/pruefung")
        assert "Schon da, kann geschlossen werden" in r.text and "Das letzte Stellwerk" in r.text and "Rote Erde" not in r.text
        r = await w.lena.post("/wuensche/schliessen", {"eins": f"radarr:{w.world.ids['Rote Erde']}"})
        assert r.headers.get("x-ok") != "1" and w.world.movies[w.world.ids["Rote Erde"]]["monitored"]  # not hers
        r = await w.admin.post("/wuensche/schliessen", {"id": [f"radarr:{i}"]})
        assert "ist geschlossen" in r.text
        assert not w.world.movies[i]["monitored"] and i in w.world.movies and not w.world.deleted
        assert f"radarr:{i}" not in w.hub.store.state.tracked
        assert any("schon da" in m["text"] for m in w.hub.db.all("SELECT * FROM messages WHERE uid=?", (LENA,)))
        assert not any(x.key == f"radarr:{i}" for x in await w.site.view.wishes())

    go(t)


def test_only_season_one_was_wanted(go):
    async def t(w):
        i, s = w.world.ids["Station Arktis"], w.world.shows[w.world.ids["Station Arktis"]]
        s["plan"] = {1: "xxx", 2: "---"}
        s["seasons"] = [{"seasonNumber": n, "monitored": True} for n in (1, 2)]
        w.world._episodes(s, ("German",), 2.0)
        w.hub.store.record_request(LENA, "series", "Station Arktis", s["tmdbId"], s["tvdbId"], [1])
        w.hub.store.track("sonarr", i, "Station Arktis", LENA, seasons=[1])
        v = (await check(w))["Station Arktis"]
        assert v.state == wc.MORE and v.only == [1] and "gewünscht war nur Staffel 1" in v.text and v.asked.startswith("Staffel 1,")
        r = await w.admin.get("/wuensche/pruefung")
        assert "Nur Staffel 1" in r.text
        await w.admin.post("/wuensche/schliessen", {"eins": v.key})
        assert [e["monitored"] for e in eps(w, "Station Arktis", 2)] == [False] * 3 and all(e["hasFile"] for e in eps(w, "Station Arktis", 1))
        assert [x["monitored"] for x in s["seasons"]] == [True, False] and s["monitored"]
        assert "Station Arktis" not in await check(w)

    go(t)


def test_what_sonarr_watches_counts(go):
    """Nobody noted the seasons (old wish): season 2 is not watched, so season 1 is all that was wanted."""
    async def t(w):
        for e in eps(w, "Hafenlichter", 2):
            e["monitored"] = False
        w.hub.store.track("sonarr", w.world.ids["Hafenlichter"], "Hafenlichter", LENA)
        v = (await check(w))["Hafenlichter"]
        assert v.state == wc.DONE and v.asked.startswith("Staffel 1,") and v.text == "Staffel 1 ist vollständig."

    go(t)


def test_more_seasons_later_are_both_wanted(go):
    async def t(w):
        st = w.hub.store
        st.record_request(LENA, "series", "X", 1, 9, [1])
        assert st.seasons_asked(9) == [1]
        st.record_request(LENA, "series", "X", 1, 9, [3])
        assert st.seasons_asked(9) == [1, 3]
        st.record_request(ADMIN, "series", "X", 1, 9)  # the whole series
        assert st.seasons_asked(9) == []
        st.record_request(ADMIN, "series", "X", 1, 9, [2])  # whoever wanted everything still does
        assert st.seasons_asked(9) == []
        st.state.requests.append({"kind": "series", "tmdb": 1, "tvdb": 8, "title": "Y", "chat_id": 5, "at": iso()})  # from before
        assert st.seasons_asked(8) == []

    go(t)


def test_episodes_only_on_the_server(go):
    async def t(w):
        i = w.world.ids["Station Arktis"]
        real = w.world._plex_eps
        gone = eps(w, "Station Arktis", 1)[3:]

        def more(tvdb, x, tok):  # Plex has the last three, Sonarr does not know
            for e in gone:
                e["hasFile"] = tvdb == 72 or e["hasFile"]
            out = real(tvdb, x, tok)
            for e in gone:
                e["hasFile"] = False
            return out

        w.world._plex_eps = more
        v = (await check(w))["Station Arktis"]
        assert v.state == wc.DONE and len(v.episodes) == 3 and "schon in Plex" in v.text
        await w.hub.wishcheck.close(v, ADMIN)
        assert [e["monitored"] for e in gone] == [False] * 3 and i in w.world.shows

    go(t)


def test_by_itself_only_what_is_sure(go):
    async def t(w):
        on_plex(w, 20)
        on_plex(w, 21, 720)  # enough, but better is wanted
        p = w.hub.wishcheck
        assert not p.auto
        await check(w)
        assert w.world.movies[w.world.ids["Das letzte Stellwerk"]]["monitored"]
        await w.lena.post("/wuensche/pruefung-schalter", {"auto": "on"})
        assert not p.auto  # only the admin
        await w.admin.post("/wuensche/pruefung-schalter", {"auto": "on"})
        await check(w)
        assert not w.world.movies[w.world.ids["Das letzte Stellwerk"]]["monitored"] and w.world.movies[w.world.ids["Rote Erde"]]["monitored"]

    go(t)


def test_left_open_stays_open(go):
    async def t(w):
        on_plex(w, 20)
        v = (await check(w))["Das letzte Stellwerk"]
        await w.admin.post("/wuensche/offen", {"eins": v.key})
        w.hub.wishcheck.auto = True
        await check(w)
        assert w.world.movies[v.arr_id]["monitored"] and not w.hub.wishcheck.closable()
        assert "Offen gelassen (1)" in (await w.admin.get("/wuensche/pruefung")).text

    go(t)


def test_a_silent_server_closes_nothing(go):
    async def t(w):
        on_plex(w, 20)
        w.hub.wishcheck.auto = True
        w.world.down.add("plex")
        await w.hub.wishcheck.run()
        assert w.hub.wishcheck.last["error"] and w.world.movies[w.world.ids["Das letzte Stellwerk"]]["monitored"]

    go(t)


# ---- books ------------------------------------------------------------------------------------------------------------------
def test_books_are_wishes_too(go):
    async def t(w):
        w.world.book(502, "Hochdruck", "Mara Beispiel")
        w.world.book(503, "Flaute", "Mara Beispiel", have=True)
        w.world.book(504, "Böen", "Mara Beispiel", release=iso(40))
        w.world.book(505, "Uninteressant", "Mara Beispiel", monitored=False)
        w.hub.tools.books.add(503, LENA, "Flaute – Mara Beispiel", "")
        r = (await w.admin.get("/wuensche")).text
        assert "Hochdruck – Mara Beispiel" in r and "Böen – Mara Beispiel" in r and "Uninteressant" not in r
        mine = (await w.lena.get("/wuensche")).text
        assert "Flaute" in mine and "Hochdruck" not in mine
        lib = (await w.admin.get("/bibliothek")).text
        assert "Flaute" in lib and "Buch, Mara Beispiel" in lib and "Windstille" in lib
        assert (await w.admin.get("/bild/book/502")).headers["content-type"] == "image/png"
        v = await check(w)
        assert v["Flaute – Mara Beispiel"].state == wc.DONE and v["Hochdruck – Mara Beispiel (2020)"].state == wc.OPEN
        await w.lena.post("/wuensche/schliessen", {"eins": v["Flaute – Mara Beispiel"].key})
        assert not w.hub.tools.books.items

    go(t)


def test_search_a_book(go):
    async def t(w):
        r = await w.admin.post("/wuensche/suchen", {"eins": "chaptarr:501"})
        assert r.status_code == 200 and any(a == "chaptarr" and b["name"] == "BookSearch" for a, b in w.world.commands), r.text
        n = len(w.world.commands)
        r = await w.admin.post("/wuensche/suchen", {"eins": "chaptarr:501"})
        assert "noch keine" in r.text and len(w.world.commands) == n

    go(t)


# ---- many at once ---------------------------------------------------------------------------------------------------------------
def test_delete_several(go):
    async def t(w):
        ids = w.world.ids
        picked = {"id": [f"radarr:{ids['Rote Erde']}", f"sonarr:{ids['Station Arktis']}", "chaptarr:501"]}
        r = await w.admin.post("/wuensche/fragen", picked)
        assert "3 Wünsche löschen?" in r.text and "Vorhandenes bleibt" in r.text and "wird aus Radarr entfernt" in r.text
        assert not w.world.deleted
        r = await w.admin.post("/wuensche/loeschen", picked)
        assert "3 Wünsche gelöscht" in r.text, r.text
        assert w.world.deleted == [("radarr", "Rote Erde")]
        assert ids["Station Arktis"] in w.world.shows and not w.world.shows[ids["Station Arktis"]]["monitored"]
        assert not w.world.books[501]["monitored"]
        left = {x.key for x in await w.site.view.wishes()}
        assert not left & set(picked["id"])

    go(t)


def test_nobody_deletes_what_is_not_theirs(go):
    async def t(w):
        ids = w.world.ids
        a, b = f"radarr:{ids['Rote Erde']}", f"radarr:{ids['Das letzte Stellwerk']}"
        st = w.hub.store
        for title, tmdb, who in (("Rote Erde", 21, [ADMIN]), ("Das letzte Stellwerk", 20, [LENA]), ("Nordlicht", 22, [LENA, ADMIN])):
            for uid in who:
                st.track("radarr", ids[title], title, uid)
                st.record_request(uid, "movie", title, tmdb)
        await w.lena.post("/wuensche/loeschen", {"id": [a, b]})
        assert not w.world.deleted  # no right at all
        w.users.users[LENA].perms.append("delete_own")
        assert "Löschen" in (await w.lena.get("/wuensche")).text
        await w.lena.post("/wuensche/loeschen", {"id": [a, b]})
        assert w.world.deleted == [("radarr", "Das letzte Stellwerk")]
        both = f"radarr:{ids['Nordlicht']}"  # the admin wants it as well
        assert "nur dein Wunsch" in (await w.lena.post("/wuensche/fragen", {"eins": both})).text
        await w.lena.post("/wuensche/loeschen", {"eins": both})
        assert len(w.world.deleted) == 1 and st.owners("movie", 22, both) == {ADMIN}

    go(t)


def test_search_several(go):
    async def t(w):
        ids = w.world.ids
        await w.admin.post("/wuensche/suchen", {"id": [f"radarr:{ids['Rote Erde']}", f"radarr:{ids['Das letzte Stellwerk']}"]})
        asked = [i for a, b in w.world.commands if b["name"] == "MoviesSearch" for i in b["movieIds"]]
        assert sorted(asked) == sorted([ids["Rote Erde"], ids["Das letzte Stellwerk"]])

    go(t)
