"""🗺 Several indexers, one shared limit: the reserve for Radarr/Sonarr is never touched, the next one takes over."""
from arrbot.core.indexers import GRAB, US, Indexers
from arrbot.core.state import utcnow

from .webworld import LENA, Web


def due(w, title):
    t = w.hub.store.track("radarr", w.world.ids[title], title, LENA)
    t.next_try = utcnow().isoformat()
    return t


def web(tmp_path, monkeypatch, ai=None):
    w = Web(tmp_path, monkeypatch, ai=ai)
    w.world.ix["ix1"].update(hits=0, max=20, say=True)
    w.world.ix["ix2"].update(hits=0, max=20, say=False)
    return w


def test_reserve_is_never_touched(tmp_path, monkeypatch):
    """The check of the plan: at the reserve the program demonstrably stops searching."""
    async def go(w):
        pool = w.hub.indexer
        i = pool.all()[0]
        assert (i.name, i.url) == ("ix1", "http://ix1") and pool.reserve == 50
        titles = ("Rote Erde", "Das letzte Stellwerk", "Nordlicht")
        for _ in range(12):
            for x in titles:
                due(w, x)
                pool._cache.clear()
            await w.hub.pilot.round()
        assert w.world.ix["ix1"]["hits"] <= 10  # half of 20
        ours = pool.count(pool.all()[0])
        assert ours.ours == 10 and pool.left_for_us(pool.all()[0]) == 0  # release lists of Radarr count as well
        before, lists = len(w.world.ix_queries), sum(1 for c in w.world.calls if c[2].endswith("/release"))
        t = due(w, "Rote Erde")
        tries = t.tries
        await w.hub.pilot.round()
        assert len(w.world.ix_queries) == before and sum(1 for c in w.world.calls if c[2].endswith("/release")) == lists
        assert t.tries == tries  # not searched: not a try
        assert "aufgebraucht" in w.hub.db.events(t.key)[0]["text"]

    web(tmp_path, monkeypatch).run(go)


def test_others_use_more_than_the_reserve(tmp_path, monkeypatch):
    async def go(w):
        pool = w.hub.indexer
        w.world.ix["ix1"].update(hits=14, max=20)  # Radarr and Sonarr asked 14 times
        assert await pool.movie(["Rote Erde"], 2016, None, lambda n: True) == []
        c = pool.count(pool.all()[0])
        assert (c.used, c.limit, c.ours, c.others) == (15, 20, 1, 14) and c.source == "indexer" and c.others_known
        assert pool.left_for_us(pool.all()[0]) == 20 - 14 - 1

    web(tmp_path, monkeypatch).run(go)


def test_next_one_takes_over(tmp_path, monkeypatch):
    async def go(w):
        pool = w.hub.indexer
        two = pool.add("Zweitkarte", "http://ix2", "zwei", ["movie"])
        w.world.nzbs = [("Rote.Erde.2016.German.1080p.WEB.x264-X", 6 * 2**30, 2040)]
        w.world.ix["ix1"]["error"] = True  # limit reached
        t = due(w, "Rote Erde")
        w.world.releases.clear()
        await w.hub.pilot.round()
        assert t.direct and [q[0] for q in w.world.ix_queries][-1] == "ix2"
        assert pool.count(pool.get(two), GRAB).ours == 1
        one = pool.all()[0]
        assert one.blocked and pool.state(one)[0] == "Pause"
        n = len([q for q in w.world.ix_queries if q[0] == "ix1"])
        await pool.movie(["Nordlicht"], 2024, None, lambda n: True)
        assert len([q for q in w.world.ix_queries if q[0] == "ix1"]) == n  # not asked again
        assert not pool.available("series")  # the second one only has movies

    web(tmp_path, monkeypatch).run(go)


def test_download_limit(tmp_path, monkeypatch):
    async def go(w):
        pool = w.hub.indexer
        i = pool.all()[0].id
        pool.change(i, max_grabs=2)
        assert pool.may_grab(i)
        pool.grabbed(i)
        assert not pool.may_grab(i)  # the other one is Radarr's
        w.world.nzbs = [("Rote.Erde.2016.German.1080p.WEB.x264-X", 6 * 2**30, 2040)]
        assert await pool.movie(["Rote Erde"], 2016, None, lambda n: True) == []

    web(tmp_path, monkeypatch).run(go)


def test_same_question_is_asked_once(tmp_path, monkeypatch):
    async def go(w):
        pool = w.hub.indexer
        for _ in range(3):
            await pool.movie(["Rote Erde"], 2016, None, lambda n: False)
        assert w.world.ix["ix1"]["hits"] == 1

    web(tmp_path, monkeypatch).run(go)


def test_counts_expire_and_silent_indexer(tmp_path, monkeypatch):
    async def go(w):
        pool = w.hub.indexer
        i = pool.add("Zweitkarte", "http://ix2", "zwei")
        for _ in range(100):
            pool.record(i, US)
        c = pool.count(pool.get(i))
        assert c.source == "angenommen" and c.limit == 200 and not c.others_known and not pool.usable(pool.get(i))
        pool.change(i, max_searches=1000)
        assert pool.usable(pool.get(i)) and pool.count(pool.get(i)).source == "eigen"
        w.hub.db.run("UPDATE indexer_calls SET at=at-90000")
        assert pool.count(pool.get(i)).used == 0

    web(tmp_path, monkeypatch).run(go)


def test_env_is_taken_over_once(tmp_path):
    from arrbot.core.db import Database

    db = Database(str(tmp_path))
    p = Indexers(db, ("https://api.karte.example/", "a"))
    assert [(i.name, i.api_key) for i in p.all()] == [("karte.example", "a")]
    assert [i.api_key for i in Indexers(db, ("https://api.karte.example/", "b")).all()] == ["b"]
    p.remove(p.all()[0].id)
    assert Indexers(db, ("https://api.karte.example/", "b")).all() == []
    db.close()


def test_fewest_tries_first(tmp_path, monkeypatch):
    async def go(w):
        old, new = due(w, "Rote Erde"), due(w, "Das letzte Stellwerk")
        old.tries, old.next_try = 9, "2020-01-01T00:00:00+00:00"
        assert w.hub.pilot._due() == [new, old]

    web(tmp_path, monkeypatch).run(go)


def test_ai_titles_only_if_tmdb_agrees(tmp_path, monkeypatch):
    asked = []

    def ai(system, prompt):
        if "Unter welchen anderen Titeln" in system:
            asked.append(prompt)
            return "Red Earth\nKometenjahr\nRote Erde 1"
        return ""

    async def go(w):
        w.world.releases.clear()
        rote = w.world.movies[w.world.ids["Rote Erde"]]
        real = w.hub.tmdb.search

        async def search(kind, q, year=None):
            return [rote["tmdbId"]] if q == "Red Earth" else await real(kind, q, year)

        w.hub.tmdb.search = search
        w.world.nzbs = [("Kometenjahr.German.1080p.WEB.x264-X", 6 * 2**30, 2040), ("Red.Earth.2016.German.1080p.WEB.x264-X", 6 * 2**30, 2040)]
        t = due(w, "Rote Erde")
        await w.hub.pilot.round()
        assert [d["title"] for d in t.direct] == ["Red.Earth.2016.German.1080p.WEB.x264-X"]
        assert await w.hub.pilot_titles("movie", rote) == ["Red Earth"] and len(asked) == 1

    web(tmp_path, monkeypatch, ai=ai).run(go)


def test_unknown_indexers_of_radarr(tmp_path, monkeypatch):
    async def go(w):
        pool = w.hub.indexer
        w.world.arr_indexers[0]["fields"][0]["value"] = "http://prowlarr:9696/1/"
        assert await pool.of_arr(w.hub.radarr) is None and await pool.may_list(w.hub.radarr, "movie")
        for _ in range(10):
            pool.record(1, US)
        pool.change(1, max_searches=20)
        assert not await pool.may_list(w.hub.radarr, "movie")  # better safe: they are probably the same ones

    web(tmp_path, monkeypatch).run(go)


# ---- the page and the counting post ---------------------------------------------------------------------------------
def test_page(tmp_path, monkeypatch):
    async def go(w):
        assert (await w.lena.get("/indexer")).status_code == 403
        r = await w.admin.get("/indexer")
        assert r.status_code == 200 and "Radarr und Sonarr: unbekannt" in r.text and 'value="eins"' not in r.text
        form = {"name": "Zweitkarte", "url": "http://ix2", "api_key": "zwei", "max_searches": "100", "kind_movie": "on"}
        await w.admin.post("/indexer", {**form, "max_searches": "viel"})
        assert len(w.hub.indexer.all()) == 1
        await w.admin.post("/indexer", form)
        two = w.hub.indexer.all()[1]
        assert (two.name, two.max_searches, two.kinds) == ("Zweitkarte", 100, ["movie"])
        r = await w.admin.post("/indexer-test")
        assert "meldet seinen Verbrauch" in r.text and "meldet keinen Verbrauch" in r.text
        assert "alle anderen" not in (await w.admin.get("/teil/indexer")).text
        w.world.ix["ix1"]["hits"] = 9
        await w.admin.post("/indexer-test")
        assert "alle anderen" in (await w.admin.get("/teil/indexer")).text
        await w.admin.post(f"/indexer/{two.id}", {**form, "api_key": "", "max_searches": "80"})
        assert w.hub.indexer.get(two.id).api_key == "zwei" and w.hub.indexer.get(two.id).max_searches == 80
        await w.admin.post(f"/indexer/{two.id}/schalten")
        assert not w.hub.indexer.get(two.id).enabled
        await w.admin.post("/indexer-reserve", {"reserve": "75"})
        assert w.hub.indexer.reserve == 75
        w.world.nzbs = [("Rote.Erde.2016.German.1080p.WEB.x264-X", 6 * 2**30, 2040)]
        r = await w.admin.post("/indexer-suche", {"q": "Rote Erde"})
        assert "Rote.Erde.2016" in r.text
        await w.admin.post("/indexer-laden/0")
        assert w.world.added_urls
        await w.admin.post(f"/indexer/{two.id}/weg")
        assert len(w.hub.indexer.all()) == 1

    web(tmp_path, monkeypatch).run(go)


def test_counting_post(tmp_path, monkeypatch):
    async def go(w):
        w.world.nzbs = [("Rote.Erde.2016.German.1080p.WEB.x264-X", 6 * 2**30, 2040)]
        b = w.lena.http  # no login needed, but the right key
        assert 'code="100"' in (await b.get("/zaehlstelle/1/api", params={"t": "search", "q": "rote", "apikey": "falsch"})).text
        assert 'code="100"' in (await b.get("/zaehlstelle/1/api", params={"t": "search", "q": "rote", "apikey": ""})).text
        await w.admin.post("/indexer-zaehlstelle", {"an": "1"})
        key = w.hub.indexer.posts["Radarr"]
        r = await b.get("/zaehlstelle/1/api", params={"t": "search", "q": "rote", "apikey": key})
        assert "Rote.Erde" in r.text and "http://ix1/get" not in r.text and "eins" not in r.text
        await b.get("/zaehlstelle/1/api", params={"t": "search", "q": "rote", "apikey": key})
        pool = w.hub.indexer
        assert pool.count(pool.get(1)).who == {"Radarr": 1} and w.world.ix["ix1"]["hits"] == 1  # the second one from the cache
        assert "Radarr" in (await w.admin.get("/teil/indexer")).text
        link = r.text.split('url="http://web')[1].split('"')[0]
        await b.get(link)
        assert pool.count(pool.get(1), GRAB).who == {"Radarr": 1}
        assert 'code="100"' in (await b.get(link.replace("/nzb/", "/nzb/0"))).text  # forged
        # limit reached: Radarr is told so in its own words, the indexer is left alone
        w.world.ix["ix1"]["error"] = True
        for q in ("a", "b"):
            assert "Request limit reached" in (await b.get("/zaehlstelle/1/api", params={"t": "search", "q": q, "apikey": key})).text
        assert w.world.ix_queries[-1][1]["q"] == "a"
        # Radarr goes through the post: its release lists are not counted twice
        w.world.arr_indexers[0]["fields"][0]["value"] = "http://web/zaehlstelle/1"
        before = pool.count(pool.get(1)).used
        await w.hub.radarr.releases(movieId=w.world.ids["Rote Erde"])
        assert pool.count(pool.get(1)).used == before

    web(tmp_path, monkeypatch).run(go)
