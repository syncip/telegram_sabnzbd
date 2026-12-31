"""Duplicates: what counts as the same, one wish for all, own choices, and that the last version always stays."""

import asyncio
import re

import pytest

from arrbot.core import dupes, tidy

from .webworld import Web

JELLY = {"jellyfin_url": "http://jelly", "jellyfin_api_key": "jf-key"}
WISH = {"ton": "de", "von": "0", "bis": "0", "gross": "0", "ziel": "quality", "mehr": "0", "bleibt": "eine", "gleich": "97", "name": "0"}
URL = "/aufraeumen/doppelt/"


@pytest.fixture
def go(tmp_path, monkeypatch):
    def run(fn, plex=True, **cfg):
        async def inner(w):
            if plex:
                w.link_plex()
            await fn(w)

        Web(tmp_path, monkeypatch, **cfg).run(inner)

    return run


def med(i, res="1080", langs=("ger",), minutes=100, gb=5, rate=5000, file=None):
    return {"id": i, "videoResolution": res, "duration": minutes * 60000, "bitrate": rate,
            "Part": [{"file": file or f"/m/{i}/{i}.mkv", "size": gb * 2**30, "Stream": [{"streamType": 2, "languageCode": x} for x in langs]}]}


def film(key, *media, ids=("tmdb://7",), title="Zwei", year=2020):
    return {"type": "movie", "ratingKey": str(key), "title": title, "year": year, "Guid": [{"id": i} for i in ids], "Media": list(media)}


def plan(*metas, **prefs):
    """{title: (what stays, what may go)}"""
    out = dupes.collect(list(metas), {**dupes.DEFAULT_PREFS, **prefs})
    return [([v.media_id for v in g.versions if v.key not in g.drop], [v.media_id for v in g.versions if v.key in g.drop]) for g in out]


def test_the_wish_decides():
    all_ = film(1, med(1, "4k", ["ger"], gb=50, rate=50000), med(2, "1080", ["ger"], gb=9, rate=9000), med(3, "1080", ["ger", "eng"], gb=8, rate=8000),
                med(4, "720", ["ger", "eng"], gb=3, rate=3000))
    assert plan(all_)[0][0] == [1]
    hd = {"resolutions": dupes.parse_resolutions("1080p")}
    assert plan(all_, **hd)[0][0] == [2]
    assert plan(all_, **hd, multi=True) == [([3], [2, 1, 4])]  # "1080p, Deutsch + Multi"
    assert plan(all_, **hd, small=True)[0][0] == [3]
    assert plan(all_, per_resolution=True)[0] == ([1, 2, 4], [3])


def test_must_and_compromise():
    mix = {"goal": "mix", "must_languages": ["de"], "min_res": 1080}
    remux, small, x265, tiny = (med(i, "1080", ["ger", "eng"], 117, gb, rate) | {"videoCodec": c} for i, gb, rate, c in
                                ((1, 28.6, 34800, "h264"), (2, 6, 7000, "h264"), (3, 3, 3500, "hevc"), (4, 1.5, 1800, "h264")))
    assert plan(film(1, remux, small, x265, tiny), **mix) == [([3], [2, 1, 4])]  # HEVC needs less for the same picture; tiny is not good enough
    assert plan(film(1, remux, small, x265, tiny), **mix, enough="high")[0][0] == [1]
    assert plan(film(1, remux, small, x265, tiny), **mix, enough="low")[0][0] == [3]
    assert plan(film(1, remux, tiny), **mix, )[0][0] == [1]
    assert plan(film(1, remux, small, x265, tiny), **{**mix, "goal": "small"})[0][0] == [4]
    assert plan(film(1, remux, small, x265, tiny), max_gb_hour=4)[0][0] == [2]  # the best picture that is not too big
    # what must be beats everything else
    uhd, low = med(5, "4k", ["eng"], 117, 20, 30000), med(6, "720", ["ger"], 117, 3, 5000)
    assert plan(film(1, uhd, small, low), **mix)[0][0] == [2]
    g = dupes.collect([film(1, remux, small, low)], {**dupes.DEFAULT_PREFS, **mix})[0]
    assert g.why == {"1:1": "22,6 GB größer, das Bild der anderen reicht", "1:6": "Unter 1080p"} and not g.lacks
    g = dupes.collect([film(1, uhd, low)], {**dupes.DEFAULT_PREFS, **mix})[0]
    assert g.versions[0].media_id == 6 and g.lacks == ["Unter 1080p"]


def test_a_video_nobody_can_play_never_wins():
    """"28 Days Later": 28.6 GB against 1.5 GB in H.266, which Plex lists as NONE and only recognised by its name."""
    mix = {"goal": "mix", "must_languages": ["de"], "min_res": 1080, "enough": "low"}
    big, h266 = med(1, "1080", ["ger"], 117, 28.6, 34800) | {"videoCodec": "h264"}, med(2, "1080", ["ger"], 117, 1.5, 1800) | {"videoCodec": "NONE"}
    assert plan(film(1, big), film(2, h266, ids=()), **mix) == [([1, 2], [])]
    assert plan(film(1, big), film(2, h266, ids=()), **mix, trust_names=True) == [([1], [2])]
    hevc = h266 | {"videoCodec": "hevc"}
    assert plan(film(1, big), film(2, hevc, ids=()), **mix, trust_names=True) == [([2], [1])]
    assert plan(film(1, big), film(2, hevc | {"duration": 114 * 60000}, ids=()), **mix, trust_names=True) == [([2, 1], [])]  # not just as long


def test_wish_at_the_start():
    assert dupes.wish(None)["goal"] == "mix" and dupes.wish('{"similarity": 95}')["min_res"] == 1080
    assert dupes.wish('{"small": true}')["goal"] == "quality"  # somebody had chosen before
    assert dupes.res_number("1080p oder besser") == 1080 and dupes.res_number("egal") == 0


def test_german_is_never_lost():
    assert plan(film(1, med(1, "4k", ["eng"]), med(2, "1080", ["ger"]), med(3, "720", ["ger"])), language_first=False) == [([1, 2], [3])]
    assert plan(film(1, med(1, "4k", ["eng"]), med(2, "1080", [""])), language_first=False) == [([1, 2], [])]  # unknown could be German
    assert plan(film(1, med(1, "1080", ["ger"]), med(2, "720", [""])))[0] == ([1], [2])


def test_other_cuts_stay_and_are_tidied_among_themselves():
    g = dupes.collect([film(1, med(1, "4k", minutes=201), med(2, "1080", minutes=178), med(3, "720", minutes=178), med(4, minutes=0) | {"duration": 0})],
                      dupes.DEFAULT_PREFS)[0]
    assert g.drop == {"1:3"} and "23 Min. kürzer" in g.why["1:2"] and g.why["1:4"] == "Laufzeit unbekannt"


def test_same_title_in_other_libraries():
    a, b = film(1, med(1, "4k"), ids=("imdb://tt7",)), film(2, med(2), ids=("tmdb://7",))
    assert plan(a, b) == []
    assert plan(a, b, film(3, med(3, "720"), ids=("tmdb://7", "imdb://tt7"))) == [([1], [2, 3])]  # the third knows both ids
    # not recognised by the server: shown, but nobody decides that but a person
    assert plan(film(1, med(1)), film(2, med(2, "720"), ids=())) == [([1, 2], [])]
    assert plan(film(1, med(1)), film(2, med(2, "720"), ids=(), year=1999)) == []
    ep = lambda key, show, m, tvdb=5, n=1: {"type": "episode", "ratingKey": str(key), "grandparentRatingKey": show, "grandparentTitle": "Dark",  # noqa: E731
                                            "parentIndex": 1, "index": n, "Media": [m], "_show": tvdb}
    assert plan(ep(1, "10", med(1)), ep(2, "20", med(2, "720"))) == [([1], [2])]
    assert plan(ep(1, "10", med(1)), ep(2, "20", med(2, "720"), tvdb=6)) == []
    # one file with two episodes must not go because one of them is there twice; one file in two libraries is one
    both = med(3, "720", file="/tv/e1e2.mkv")
    g = dupes.collect([ep(1, "10", med(1)), ep(2, "10", both), ep(3, "10", both, n=2)], dupes.DEFAULT_PREFS)
    assert len(g) == 1 and not g[0].drop and g[0].versions[1].locked == "Enthält auch Dark S01E02"
    assert plan(film(1, med(1, file="/x.mkv")), film(2, med(1, file="/x.mkv"))) == []


def test_jellyfin_never_takes_a_good_file_along():
    def locked(*files, more=()):
        m = film("x", *(med(f"v{i}", res, file=f) for i, (f, res) in enumerate(files)))
        g = tidy.doubles(tidy.Scan("Jellyfin", [m, *more]), dupes.DEFAULT_PREFS)[0]
        return [bool(v.locked) for v in g.versions]

    assert locked(("/m/Zwei/a.mkv", "1080"), ("/m/Zwei/b.mkv", "720")) == [True, True]
    assert locked(("/m/Zwei/gut/a.mkv", "1080"), ("/m/Zwei/b.mkv", "720")) == [False, True]
    assert locked(("/m/Zwei/a.mkv", "1080"), ("/m/Zwei alt/b.mkv", "720")) == [False, False]
    assert locked(("/m/Zwei/a.mkv", "1080"), ("/m/alle/b.mkv", "720"), more=[film(9, med(9, file="/m/alle/c.mkv"), ids=("tmdb://9",))]) == [False, True]


def key(html, text):
    """The key of the version whose file name holds the text."""
    part = next(p for p in html.split('<div class="ver')[1:] if text in p)
    return re.search(r'name="v:([^"]+)"', part)[1]


def files(html):
    return set(re.search(r'name="dateien" value="([^"]*)"', html)[1].split())


def three(w):
    w.world.twice(16, {"res": 2160, "langs": ["German"], "gb": 40, "file": "/4k/Sand/sand.4k.mkv"},
                  {"res": 1080, "langs": ["German", "English"], "gb": 9, "file": "/data/movies/Sand/sand.1080.mkv"},
                  {"res": 720, "langs": ["German"], "gb": 3, "file": "/data/movies/Sand/sand.720.mkv"}, arr=1)
    w.world.twice(12, {"res": 1080, "langs": ["German"], "gb": 9, "file": "/data/movies/W/w.a.mkv"},
                  {"res": 720, "langs": ["German"], "gb": 3, "file": "/data/movies/W/w.b.mkv"}, arr=1)


def test_page_wish_choice_delete(go):
    async def t(w):
        three(w)
        html = (await w.admin.get("/aufraeumen?liste=doppelt")).text
        k4, k1, k7, wa, wb = (key(html, x) for x in ("sand.4k", "sand.1080", "sand.720", "w.a.mkv", "w.b.mkv"))
        assert "Doppelt (2)" in html and "von Radarr verwaltet" in html and ">3</strong> Dateien zum" in html
        # nobody has chosen anything: German, 1080p or better, of those the small one
        assert files((await w.admin.post(URL + "pruefen")).text) == {k4, k7, wb} and "Gut genug ist das Bild" in html
        r = await w.admin.post(URL + "regel", WISH)
        assert r.headers["hx-trigger"] == "neu"
        html = (await w.admin.get("/aufraeumen?liste=doppelt")).text
        assert files((await w.admin.post(URL + "pruefen")).text) == {k1, k7, wb} and "Gut genug ist das Bild" not in html
        # at most 1080p
        await w.admin.post(URL + "regel", {**WISH, "bis": "1080"})
        assert files((await w.admin.post(URL + "pruefen")).text) == {k4, k7, wb}
        assert "Ton auf Deutsch, höchstens 1080p" in dupes.prefs_text(w.hub.tools._dupe_prefs())  # the bot uses the same wish
        assert "liegt über" in (await w.admin.post(URL + "regel", {**WISH, "von": "2160", "bis": "1080"})).text
        assert "passt nicht" in (await w.admin.post(URL + "regel", {**WISH, "ziel": "quatsch"})).text
        await w.admin.post(URL + "regel", WISH)
        # own choice
        gid = re.search(r'name="gruppe" value="([^"]+)"', html.split("Sand im Getriebe")[0].rsplit("<form", 1)[1])[1]
        r = await w.admin.post(URL + "wahl", {"gruppe": gid, f"v:{k4}": "weg", f"v:{k1}": "weg", f"v:{k7}": "weg"})
        assert "Eine Version muss bleiben" in r.text and 'hx-swap-oob="true"' in r.text
        r = await w.admin.post(URL + "wahl", {"gruppe": gid, f"v:{k4}": "bleibt", f"v:{k1}": "weg", f"v:{k7}": "weg"})
        assert "selbst ausgewählt" in r.text and "Radarr kennt die Datei, die bleibt, nicht" in r.text
        await w.admin.post(URL + "regel", WISH | {"bis": "720"})
        r = await w.admin.post(URL + "pruefen")
        assert files(r.text) == {k1, k7, wa} and "Radarr kennt bei 1 Titel" in r.text  # stays although the wish changed
        assert files((await w.admin.post(URL + "pruefen", {"suche": "sand"})).text) == {k1, k7}
        assert "Es ist nichts ausgewählt" in (await w.admin.post(URL + "pruefen", {"art": "series"})).text
        # deleting: Radarr would load it again, so it stops looking for it
        r = await w.admin.post(URL + "loeschen", {"dateien": f"{k1} {k7} erfunden:1"})
        assert "2 doppelte Dateien gelöscht" in r.text and "1 passen nicht mehr" in r.text
        assert list(w.world.on_server["movie"][16]["versions"].values())[0]["res"] == 2160
        sand = w.world.ids["Sand im Getriebe"]
        assert not w.world.movies[sand]["monitored"] and ("radarr", {"name": "RescanMovie", "movieIds": [sand]}) in w.world.commands
        # the last version never goes, whatever is sent
        await w.admin.post(URL + "loeschen", {"dateien": f"{k4} {wa} {wb}"})
        assert len(w.world.deleted) == 2 and len(w.world.on_server["movie"][12]["versions"]) == 2
        await w.admin.post(URL + "loeschen", {"dateien": wa})
        assert w.world.movies[w.world.ids["Windstille"]]["monitored"]  # Radarr's own file stayed
        assert "Nichts ist doppelt" in (await w.admin.get("/aufraeumen?liste=doppelt")).text
        for path in ("regel", "wahl", "pruefen", "loeschen", "suchen", "verwerfen", "wie"):
            assert (await w.lena.post(URL + path, hx=False)).status_code == 403

    go(t)


def test_choice_goes_with_new_versions_and_back(go):
    async def t(w):
        three(w)
        html = (await w.admin.get("/aufraeumen?liste=doppelt")).text
        gid = min(re.findall(r'name="gruppe" value="(16:[^"]+)"', html))
        r = await w.admin.post(URL + "wahl", {"gruppe": gid, "was": "alle"})
        assert "selbst ausgewählt" in r.text and 'value="weg" checked' not in r.text
        assert "Vorschlag nehmen" in r.text
        assert 'value="weg" checked' in (await w.admin.post(URL + "wahl", {"gruppe": gid, "was": "vorschlag"})).text
        await w.admin.post(URL + "wahl", {"gruppe": gid, "was": "alle"})
        w.world.on_server["movie"][16]["versions"][169] = {"res": 480, "langs": ["German"], "gb": 1, "file": "/data/neu.mkv"}
        assert "2 Titel sind doppelt" in (await w.admin.post(URL + "suchen")).text
        assert len(files((await w.admin.post(URL + "pruefen", {"suche": "Sand"})).text)) == 3  # another version: the old choice no longer fits
        await w.admin.post(URL + "verwerfen")
        assert w.hub.db.get("dupes:wahl") == {}

    go(t)


def test_many_in_the_background(go, monkeypatch):
    monkeypatch.setattr("arrbot.web.doppelt.PATIENCE", 0.3)

    async def t(w):
        three(w)
        await w.admin.get("/aufraeumen?liste=doppelt")
        ids = " ".join(files((await w.admin.post(URL + "pruefen")).text))
        gate, real = asyncio.Event(), w.hub.servers.plex.delete_media

        async def slow(*a):
            await gate.wait()
            await real(*a)

        monkeypatch.setattr(w.hub.servers.plex, "delete_media", slow)
        r = await w.admin.post(URL + "loeschen", {"dateien": ids})
        assert "3 Dateien werden gelöscht" in r.text
        assert "schon gelöscht" in (await w.admin.post(URL + "loeschen", {"dateien": ids})).text
        assert "von 3 Dateien gelöscht" in (await w.admin.get(URL + "stand", hx=True)).text
        gate.set()
        await asyncio.gather(*w.hub.background)
        assert len(w.world.deleted) == 3
        assert (await w.admin.get(URL + "stand", hx=True)).headers["hx-trigger"] == "neu"
        assert "3 doppelte Dateien gelöscht" in (await w.admin.get("/meldungen")).text

    go(t)


def test_same_for_all_episodes(go):
    async def t(w):
        plex = w.world._plex_eps

        def eps(tvdb, x, tok):
            out = plex(tvdb, x, tok)
            if tvdb == 71:
                for e in out:
                    i = int(e["ratingKey"])
                    e["Media"].append(w.world._version(i * 10 + 5, {"res": 720 if e["index"] < 8 else 480, "langs": ["German"], "gb": 1, "file": f"/x/{i}.mkv"}))
                    e["Media"][0]["duration"] = 6000000
            return out

        w.world._plex_eps = eps
        html = (await w.admin.get("/aufraeumen?liste=doppelt&art=series&suche=Hafenlichter")).text
        first = html.split('name="gruppe" value="')[1]
        gid, keys = first.split('"')[0], re.findall(r'id="w-([^"]+)"', first.split("</form>")[0])
        await w.admin.post(URL + "wahl", {"gruppe": gid, f"v:{keys[0]}": "weg", f"v:{keys[1]}": "bleibt"})
        r = await w.admin.post(URL + "wie", {"gruppe": gid})
        assert re.search(r"Für \d+ Folgen von Hafenlichter übernommen. \d+ haben andere", r.text), r.text

    go(t)


def test_jellyfin_page(go):
    async def t(w):
        assert "Jellyfin würde alles löschen" in (await w.admin.get("/aufraeumen?liste=doppelt")).text
        await w.admin.post(URL + "loeschen", {"dateien": "m16:m16-1"})
        assert not w.world.deleted

    go(t, plex=False, **JELLY)



def shelf(w):
    """One book with two EPUBs and a PDF, one with two volumes, one with two entries."""
    f = lambda i, name, mb=2: {"id": i, "path": f"/books/{name}", "size": mb * 2**20}  # noqa: E731
    w.world.book(601, "Doppelband", "Ina Muster", have=True)
    w.world.book(602, "Reihe", "Ina Muster", have=True)
    w.world.book(603, "Insel", "Ina Muster", have=True)
    w.world.book(604, "Insel", "Ina Muster", have=True)
    w.world.book_files = {601: [f(1, "D/Doppelband.epub", 3), f(2, "D/Doppelband (1).epub"), f(3, "D/Doppelband.pdf", 9)],
                          602: [f(4, "R/Reihe 1.epub"), f(5, "R/Reihe 2.epub")], 603: [f(6, "I/Insel.epub")], 604: [f(7, "J/Insel.epub")]}


def test_books(go):
    async def t(w):
        if w.hub.tools.chaptarr is None:
            pytest.skip("Chaptarr fehlt in dieser Testwelt")
        shelf(w)
        html = (await w.admin.get("/aufraeumen?liste=doppelt&art=book")).text
        assert "Doppelband – Ina Muster" in html and "vielleicht ein anderer Band" in html and "vielleicht eine andere Ausgabe" in html
        assert files((await w.admin.post(URL + "pruefen", {"art": "book"})).text) == {"buch601:2"}  # only what is surely the same
        await w.admin.post(URL + "regel", {"buecher": "eine"})
        assert files((await w.admin.post(URL + "pruefen", {"art": "book"})).text) == {"buch601:2", "buch601:3"}
        r = await w.admin.post(URL + "loeschen", {"dateien": "buch601:2 buch604:7"})
        assert "2 doppelte Dateien gelöscht" in r.text
        assert w.world.deleted == [("chaptarr", "2"), ("chaptarr", "7")]
        assert not w.world.books[604]["monitored"] and w.world.books[601]["monitored"]  # an empty entry would be loaded again
        await w.admin.post(URL + "loeschen", {"dateien": "buch601:1 buch601:3"})
        assert len(w.world.deleted) == 2  # never all of them

    go(t)


def test_slow_servers_do_not_block_the_page(go, monkeypatch):
    async def t(w):
        three(w)
        gate, real = asyncio.Event(), w.hub.servers.plex.section_items

        async def slow(*a, **kw):
            await gate.wait()
            return await real(*a, **kw)

        monkeypatch.setattr(w.hub.servers.plex, "section_items", slow)
        w.hub.twice.wait = w.hub.report.wait = 0.05
        r = await w.admin.get("/aufraeumen?liste=doppelt")
        assert "Beim ersten Mal" in r.text and "data-sucht" in r.text and "Nichts ist doppelt" not in r.text
        assert "wird noch gesucht" in (await w.admin.post(URL + "pruefen")).text
        assert "data-sucht" in (await w.admin.get(URL + "sucht", hx=True)).text
        gate.set()
        await asyncio.gather(*w.hub.background)
        assert (await w.admin.get(URL + "sucht", hx=True)).headers["hx-trigger"] == "neu"
        assert "Doppelt (2)" in (await w.admin.get("/aufraeumen?liste=doppelt")).text
        # looking again: the old list stays until the new one is there
        gate.clear()
        assert "Suche läuft" in (await w.admin.post(URL + "suchen")).text
        r = await w.admin.get("/aufraeumen?liste=doppelt")
        assert "letzte Liste" in r.text and "sand.4k" in r.text
        gate.set()
        await asyncio.gather(*w.hub.background)
        # known again after a restart
        from arrbot.core import tidy as t_
        kept = t_.from_json(w.hub.db.get("dupes:scan")["scan"])
        assert len(t_.doubles(kept, dupes.DEFAULT_PREFS)) == 2
        # the server is down: said so, and the old list stays
        w.world.down.add("plex")
        w.hub.twice.wait = 5
        assert "nicht erreichbar" in (await w.admin.post(URL + "suchen")).text
        r = await w.admin.get("/aufraeumen?liste=doppelt")
        assert "nicht erreichbar" in r.text and "sand.4k" in r.text
        n = len(w.world.deleted)
        r = await w.admin.post(URL + "loeschen", {"dateien": "16:160 16:162"})
        assert "0 doppelte" in r.text and len(w.world.deleted) == n and w.hub.twice.value is not None  # cannot be checked: nothing goes

    go(t)


def test_few_requests(go):
    """Audio tracks only of what is there twice, many titles in one request, Jellyfin not at all when there is Plex."""
    async def t(w):
        three(w)
        w.world.calls.clear()
        await w.admin.get("/aufraeumen?liste=doppelt")
        asked = [p for h, _, p in w.world.calls if h == "plex" and "/metadata/" in p]
        assert len(asked) == 1 and "," in asked[0]
        assert not [1 for h, _, p in w.world.calls if h == "jelly" and p == "/Items"]

    go(t, **JELLY)
