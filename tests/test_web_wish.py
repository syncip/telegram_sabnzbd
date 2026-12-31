"""A wish on the web page: the fields that appear, the way until it is in Plex, and nobody gets past the limits."""

import asyncio
import re

import pytest

from arrbot.ai import understand

from .webworld import LENA, Web

SOFA = "Zwei Brüder und ein Sofa"


def field(html, name, value):
    m = re.search(rf'<input[^>]*name="{name}"[^>]*value="{value}"[^>]*>', html)
    return m[0] if m else ""


def test_a_wish_ends_in_plex(tmp_path, monkeypatch):
    web = Web(tmp_path, monkeypatch)

    async def go(w):
        w.link_plex()
        w.world.auto.add(81)
        await w.hub.tracker.poll()
        r = await w.lena.post("/neu/suche", {"q": f"{SOFA} Staffel 1 bis 3 in 1080p auf Deutsch"})
        assert SOFA in r.text and "disabled" not in field(r.text, "staffel", 2)
        assert all("checked" in field(r.text, "staffel", n) for n in (1, 2, 3)) and "checked" not in field(r.text, "staffel", 4)
        assert "checked" in field(r.text, "res", 1080) and not w.world.shows.get("neu")
        form = {"kind": "series", "id": "81", "umfang": "some", "staffel": ["1", "2", "3"], "res": "1080", "ton": "de"}
        r = await w.lena.post("/neu/stand", form)
        assert "Staffel" in r.text and "Wünschen" in r.text and "disabled" not in r.text
        r = await w.lena.post("/neu/wuenschen", form)
        assert "Ist notiert" in r.text, r.text
        show = next(s for s in w.world.shows.values() if s["tvdbId"] == 81)
        assert [s["seasonNumber"] for s in show["seasons"] if s["monitored"]] == [1, 2, 3]
        assert "lädt" in (await w.lena.get("/wuensche")).text.lower() or w.world.slots
        w.world.step(50)
        w.site.view.forget()
        assert SOFA in (await w.lena.get("/downloads")).text
        for _ in range(4):
            w.world.step(100)
            await w.hub.tracker.poll()
            for t in w.hub.store.state.tracked.values():  # a season pack is summed up after three quiet minutes
                if t.job:
                    t.job["last"] = "2020-01-01T00:00:00+00:00"
        assert not w.world.slots
        told = [m["text"] for m in w.hub.db.messages(LENA)]
        assert any(SOFA in t for t in told), told
        w.site.view.forget()
        page = (await w.lena.get(f"/titel/series/{show['id']}?staffel=1")).text
        assert "vorhanden" in page and "fehlt" not in re.sub(r"<title>.*?</title>", "", page).split("Verlauf")[0]
        assert 81 in w.world.on_server["series"]  # Plex shows it

    web.run(go)


def test_quota_cannot_be_bypassed(tmp_path, monkeypatch):
    async def go(w):
        w.users.set_limit(LENA, "staffeln_monat", 2)
        form = {"kind": "series", "id": "81", "umfang": "some", "staffel": ["1", "2", "3"], "res": "1080", "ton": "de"}
        r = await w.lena.post("/neu/stand", form)
        assert "Nur die ersten 2 nehmen" in r.text and "disabled" in r.text
        await w.lena.post("/neu/wuenschen", form)  # the button is ignored, sent anyway
        await w.lena.post("/neu/wuenschen", {**form, "umfang": "all"})
        assert not any(s["tvdbId"] == 81 for s in w.world.shows.values())
        # twice at the same moment: only what fits
        two = {**form, "staffel": ["1", "2"]}
        await asyncio.gather(w.lena.post("/neu/wuenschen", two), w.lena.post("/neu/wuenschen", {**two, "staffel": ["3", "4"]}))
        show = next(s for s in w.world.shows.values() if s["tvdbId"] == 81)
        assert len([s for s in show["seasons"] if s["monitored"]]) == 2
        # one more season of what is there, over the card, the search button of an episode, the offer
        await w.lena.post("/neu/wuenschen", {**two, "staffel": ["5"]})
        assert len([s for s in w.world.shows[show["id"]]["seasons"] if s["monitored"]]) == 2

    Web(tmp_path, monkeypatch).run(go)


def test_several_movies_at_once_stay_in_the_quota(tmp_path, monkeypatch):
    async def go(w):
        w.users.set_limit(LENA, "filme_woche", 1)
        before = len(w.world.movies)
        await asyncio.gather(*(w.lena.post("/neu/wuenschen", {"kind": "movie", "id": str(i), "res": "1080", "ton": "de"}) for i in (41, 42, 43, 44)))
        assert len(w.world.movies) == before + 1
        await w.lena.post("/neu/suche", {"q": "Sturmkinder alle Teile"})
        r = await w.lena.post("/neu/reihe", {"teil": ["33", "34"], "res": "1080", "ton": "de"})
        assert len(w.world.movies) == before + 1, r.text
        w.users.set_limit(LENA, "filme_woche", 0)
        r = await w.lena.post("/neu/stand", {"kind": "movie", "id": "44", "res": "1080", "ton": "de"})
        assert "disabled" in r.text

    Web(tmp_path, monkeypatch).run(go)


def test_quality_cannot_be_bypassed(tmp_path, monkeypatch):
    async def go(w):
        w.users.users[LENA].quality = 1080
        r = await w.lena.post("/neu/suche", {"q": "Kometenjahr in 4K"})
        assert "disabled" in field(r.text, "res", 2160) and "checked" not in field(r.text, "res", 2160)
        before = len(w.world.movies)
        await w.lena.post("/neu/wuenschen", {"kind": "movie", "id": "44", "res": "2160", "ton": "de"})
        await w.lena.post("/neu/wuenschen", {"kind": "movie", "id": "44", "res": "9999", "ton": "de"})
        assert len(w.world.movies) == before
        await w.admin.post("/neu/wuenschen", {"kind": "movie", "id": "44", "res": "2160", "ton": "de"})
        assert len(w.world.movies) == before + 1

    Web(tmp_path, monkeypatch).run(go)


def test_a_missing_profile_is_created(tmp_path, monkeypatch):
    async def go(w):
        n = len(w.world.profiles["radarr"])
        form = {"kind": "movie", "id": "44", "res": "720", "ton": "de+en"}
        assert "neu angelegt" in (await w.admin.post("/neu/stand", form)).text and len(w.world.profiles["radarr"]) == n  # only looking changes nothing
        r = await w.admin.post("/neu/wuenschen", form)
        assert "Ist notiert" in r.text and len(w.world.profiles["radarr"]) == n + 1
        m = next(x for x in w.world.movies.values() if x["tmdbId"] == 44)
        assert m["qualityProfileId"] == w.world.profiles["radarr"][-1]["id"]
        assert "neu angelegt" not in (await w.admin.post("/neu/stand", {**form, "id": "43"})).text

    Web(tmp_path, monkeypatch).run(go)


def test_approval_first(tmp_path, monkeypatch):
    async def go(w):
        w.hub.approvals.add(LENA)
        before = len(w.world.movies)
        form = {"kind": "movie", "id": "44", "res": "1080", "ton": "de"}
        assert "erst freigeben" in (await w.lena.post("/neu/stand", form)).text
        await w.lena.post("/neu/wuenschen", form)
        assert len(w.world.movies) == before
        page = (await w.admin.get("/wuensche")).text
        pid = re.search(r"/freigabe/([\w-]+)", page)[1]
        assert (await w.lena.post(f"/freigabe/{pid}", {"ja": "1"}, hx=False)).status_code == 403
        await w.admin.post(f"/freigabe/{pid}", {"ja": "1"})
        assert len(w.world.movies) == before + 1

    Web(tmp_path, monkeypatch).run(go)


def test_foreign_titles(tmp_path, monkeypatch):
    async def go(w):
        i = w.world.ids["Rote Erde"]
        for url in (f"/suchen/movie/{i}", f"/pause/movie/{i}", f"/weiter/movie/{i}", f"/loeschen/movie/{i}", f"/titel/movie/{i}/versionen", f"/titel/movie/{i}/laden",
                    "/downloads/pause", "/downloads/tempo"):
            r = await w.lena.post(url, {"dateien": "1", "guid": "x", "an": "1", "mb": "1"}, hx=False)
            assert r.status_code in (400, 403, 404, 502), (url, r.status_code)
        assert i in w.world.movies and not w.world.commands
        r = await w.admin.post(f"/loeschen/movie/{i}", {"dateien": "1"})
        assert i not in w.world.movies, r.text

    Web(tmp_path, monkeypatch).run(go)


def test_versions_and_loading_one_anyway(tmp_path, monkeypatch):
    async def go(w):
        i = w.world.ids["Rote Erde"]
        r = await w.admin.post(f"/titel/movie/{i}/versionen")
        assert r.status_code == 200 and ("Trotzdem laden" in r.text or "gefunden" in r.text), r.text
        guid = re.search(r"guid&#34;: ?&#34;([^&]+)", r.text)
        if guid:
            r = await w.admin.post(f"/titel/movie/{i}/laden", {"guid": guid[1], "wo": ""})
            assert w.world.slots, r.text

    Web(tmp_path, monkeypatch).run(go)


def test_collection_book_idea_and_nothing(tmp_path, monkeypatch):
    async def go(w):
        r = await w.lena.post("/neu/suche", {"q": "Sturmkinder alle Teile"})
        assert "disabled" in field(r.text, "teil", 31) and "checked" in field(r.text, "teil", 33)
        r = await w.lena.post("/neu/suche", {"q": "Buch Tiefdruck als epub"})
        assert "Tiefdruck" in r.text and "checked" in field(r.text, "format", "epub")
        r = await w.lena.post("/neu/buch", {"buch": "0", "format": "epub"})
        assert "toast bad" not in r.text, r.text
        r = await w.lena.post("/neu/suche", {"q": "was Lustiges unter 90 Minuten"})
        assert "Wonach ist dir?" in r.text and '<option value="90" selected>' in r.text
        r = await w.lena.post("/neu/ideen", {"art": "movie", "minuten": "90", "stimmung": "lustig"})
        assert "Vorschläge" in r.text
        r = await w.lena.post("/neu/suche", {"q": "Xyzzy Quux Frobnitz"})
        assert "Nichts gefunden" in r.text
        assert (await w.lena.post("/neu/suche", {"q": "<script>alert(1)</script>"})).text.count("<script>") == 0

    Web(tmp_path, monkeypatch).run(go)


def test_the_ai_helps_when_the_words_are_no_title(tmp_path, monkeypatch):
    def ai(system, prompt):
        return '{"art":"series","titel":"%s","staffeln":[2]}' % SOFA if "Brüder" in prompt else "{}"

    async def go(w):
        r = await w.lena.post("/neu/suche", {"q": "diese Serie mit den Brüdern auf der Couch, zweite Staffel"})
        assert SOFA in r.text and "checked" in field(r.text, "staffel", 2)

    Web(tmp_path, monkeypatch, ai=ai).run(go)


@pytest.mark.parametrize("text, want", [
    ("Dark Staffel 2 auf Deutsch", dict(title="Dark", seasons=[2], sound="de")),
    ("Two and a half Men Staffel 1 bis 3 in 720p", dict(title="Two and a half Men", seasons=[1, 2, 3], res=720)),
    ("Blade Runner 2049", dict(title="Blade Runner 2049", year=None)),
    ("Dune 2021 in 4K", dict(title="Dune", year=2021, res=2160)),
    ("1917", dict(title="1917")),
    ("Buch Der Schwarm als epub", dict(kind="book", title="Der Schwarm")),
    ("Harry Potter alle Teile", dict(kind="collection", title="Harry Potter")),
    ("was Lustiges unter 90 Minuten", dict(kind="idea", max_minutes=90)),
    ("Staffel 3 von Dark", dict(title="Dark", seasons=[3])),
])
def test_rules(text, want):
    a = understand.rules(text)
    assert {k: getattr(a, k) for k in want} == want
