"""The condition page, links to the other programs, reports, own preferences, German audio on the title page."""

import pytest

from arrbot.core import health
from arrbot.sources.arr import ArrError

from .webworld import ADMIN, LENA, Web


@pytest.fixture
def go(tmp_path, monkeypatch):
    def run(fn, **cfg):
        w = Web(tmp_path, monkeypatch, **cfg)

        async def inner(w):
            w.link_plex()
            await fn(w)
        w.run(inner)
    return run


INDEXER = {"source": "IndexerStatusCheck", "type": "warning", "message": "Indexers unavailable: Schatzkarte", "wikiUrl": "https://wiki.example/x"}


def test_all_fine_and_links(go):
    async def t(w):
        r = await w.admin.get("/zustand")
        assert "Geprüft und in Ordnung" in r.text and "Radarr: Version 5.0" in r.text and "Speicherplatz" in r.text
        assert 'href="http://web' in r.text  # "radarr" is a name only Docker knows: the machine of this page
        assert "Radarr antwortet nicht" not in r.text
        w.hub.cfg.links = "radarr=https://filme.example/;sabnzbd=http://10.0.0.1:8080;boese=javascript:alert(1);sonarr=javascript:alert(1)"
        html = (await w.admin.get("/zustand/teil")).text
        assert 'href="https://filme.example"' in html and 'href="http://10.0.0.1:8080"' in html and "javascript" not in html

    go(t)


def test_down_says_why_and_where(go):
    async def t(w):
        w.world.down.add("radarr")
        html = (await w.admin.get("/zustand")).text
        assert "Radarr antwortet nicht" in (await w.admin.get("/")).text and "Zum Zustand" not in (await w.lena.get("/")).text
        assert "Radarr antwortet nicht" in html and "Läuft der Container von Radarr?" in html and 'href="/einstellungen/radarr"' in html
        w.world.down.clear()
        html = (await w.admin.post("/zustand/pruefen")).text
        assert "Radarr antwortet nicht" not in html

    go(t)


def test_warning_is_explained_repaired_or_muted(go):
    async def t(w):
        w.world.warnings["radarr"] = [INDEXER]
        w.world.warnings["sonarr"] = [{"source": "UpdateCheck", "type": "warning", "message": "New update", "wikiUrl": "javascript:x"}]
        html = (await w.admin.get("/zustand")).text
        assert "sucht dort nicht" in html and "/settings/indexers" in html and "https://wiki.example/x" in html and "javascript" not in html
        # only what was offered
        assert "gibt es nicht mehr" in (await w.admin.post("/zustand/beheben", {"was": "kategorien:Radarr:1"})).text
        r = await w.admin.post("/zustand/beheben", {"was": "warnung:Radarr:IndexerStatusCheck"})
        assert "Danach ist die Warnung weg" in r.text and r.headers["hx-trigger"] == "neu"
        html = (await w.admin.get("/zustand/teil")).text
        assert "Schatzkarte" not in html and "New update" in html
        await w.admin.post("/zustand/stumm", {"was": "Sonarr|UpdateCheck"})
        assert "New update" not in (await w.admin.get("/zustand/teil")).text
        assert (await w.lena.post("/zustand/beheben", {"was": "alles"}, hx=False)).status_code == 403

    go(t)


def test_repairs_itself_and_tells(go):
    async def t(w):
        w.world.warnings["radarr"] = [INDEXER]
        await w.hub.arr_health_round()
        await w.hub.arr_health_round()
        assert "neu getestet, geht wieder" in (await w.admin.get("/zustand")).text and not w.world.warnings

    go(t)


def test_unmonitored_wish_is_started(go):
    async def t(w):
        m = w.world.movies[w.world.ids["Rote Erde"]]
        w.hub.store.track("radarr", m["id"], "Rote Erde", LENA)
        m["monitored"] = False
        assert "nicht überwacht" in (await w.admin.get("/zustand")).text
        await w.admin.post("/zustand/beheben", {"was": "alles"})
        assert m["monitored"] and w.world.commands
        assert "nicht überwacht" not in (await w.admin.get("/zustand/teil")).text

    go(t)


def test_failed_job_and_unknown(go):
    async def t(w):
        w.hub.clock.every("speicher", lambda: 1 / 0, 3600)
        await w.hub.clock.fire(w.hub.clock.jobs["speicher"])
        assert "ZeroDivisionError" in (await w.admin.get("/zustand")).text
        assert "Geht noch nicht" in (await w.admin.post("/zustand/beheben", {"was": "job:speicher"})).text
        w.hub.clock.jobs["speicher"].run = lambda: None
        await w.admin.get("/zustand/teil")
        assert "Erledigt" in (await w.admin.post("/zustand/beheben", {"was": "job:speicher"})).text
        from arrbot.core import condition
        for bad in ("job:nein", "suchen:movie:x", "warnung:Nichts:Y", ""):
            with pytest.raises(ArrError):
                await condition.repair(w.hub, ADMIN, bad)
        assert health.Check("x", True, "").ok

    go(t)


def test_title_links_and_plex(go):
    async def t(w):
        i = w.world.ids["Nachtfähre"]
        w.hub.cfg.links = "radarr=http://10.0.0.1:7878"
        html = (await w.admin.get(f"/titel/movie/{i}")).text
        tmdb = w.world.movies[i]["tmdbId"]
        assert f"https://www.themoviedb.org/movie/{tmdb}" in html and "https://www.imdb.com/title/tt" in html and "http://10.0.0.1:7878/movie/" in html
        assert "10.0.0.1:7878" not in (await w.lena.get(f"/titel/movie/{i}")).text  # not for users
        for b in (w.admin, w.lena):
            r = await b.get(f"/titel/movie/{i}/in/plex")
            assert r.status_code == 302 and r.headers["location"].startswith("https://app.plex.tv/desktop/#!/server/maschine/details?key=")
        r = await w.admin.get(f"/titel/movie/{w.world.ids['Rote Erde']}/in/plex")
        assert r.status_code == 404 and "noch nicht" in r.text
        assert (await w.admin.get(f"/titel/movie/{i}/in/kodi")).status_code == 404
        # an episode of another show
        s = w.world.ids["Hafenlichter"]
        assert "gehört nicht" in (await w.admin.post(f"/titel/series/{s}/versionen", {"folge": "99999999"})).text

    go(t)


def test_german_sound_on_the_title_page(go):
    async def t(w):
        i, s = w.world.ids["Nachtfähre"], w.world.ids["Hafenlichter"]
        assert 'class="stack"' in (await w.admin.post(f"/titel/movie/{i}/ton")).text
        assert 'class="stack"' in (await w.admin.post(f"/titel/series/{s}/ton", {"was": "folgen", "staffel": "1"})).text
        assert not w.world.deleted  # asked first
        assert "Admin" in (await w.lena.post(f"/titel/movie/{i}/ton")).text or "darf" in (await w.lena.post(f"/titel/movie/{i}/ton")).text
        r = await w.lena.post(f"/titel/movie/{w.world.ids['Rote Erde']}/ton", {"was": "bescheid"})
        assert r.status_code == 200 and "Rote Erde" in (await w.lena.get("/ich/vorlieben")).text
        wid = w.hub.profile_db.watches(LENA)[0]["id"]
        await w.admin.post("/ich/vorlieben/weg", {"was": f"deutsch:{wid}"})  # not the admin's own
        assert w.hub.profile_db.watches(LENA)
        await w.lena.post("/ich/vorlieben/weg", {"was": f"deutsch:{wid}"})
        assert not w.hub.profile_db.watches(LENA)

    go(t)


def test_own_preferences(go):
    async def t(w):
        await w.lena.post("/ich/vorlieben", {"mag": ["Krimi", "Quatsch"], "nie": ["Horror", "Krimi"], "jahr": "1990", "sterne": "6,5", "tag": "6", "neu": "Ich schaue mit Kindern"})
        p = w.hub.profile_db.prefs(LENA)
        assert (p.like, set(p.avoid), p.from_year, p.min_rating, p.digest_day, p.notes) == ([], {"Horror", "Krimi"}, 1990, 6.5, 6, ["Ich schaue mit Kindern"])
        html = (await w.lena.get("/ich/vorlieben")).text
        assert "Ich schaue mit Kindern" in html and 'value="6,5"' in html
        assert "Zahlen" in (await w.lena.post("/ich/vorlieben", {"jahr": "neulich"})).text
        await w.lena.post("/ich/vorlieben/ruhe", {"minuten": "60"})
        assert str(LENA) in w.hub.store.state.muted and "Jetzt wieder melden" in (await w.lena.get("/ich/vorlieben")).text
        await w.lena.post("/ich/vorlieben/ruhe")
        assert str(LENA) not in w.hub.store.state.muted
        assert "erlaubt" in (await w.lena.post("/ich/vorlieben/seite", {"url": "https://x.example"})).text
        await w.lena.post("/ich/vorlieben/vergessen")
        assert not w.hub.profile_db.prefs(LENA).avoid

    go(t)


def test_rules_and_questions(go):
    async def t(w):
        await w.admin.post("/zustand/regeln", {"wer": str(LENA), "art": "movie", "genre": "Horror", "gb": "12,5"})
        r = w.hub.approvals.rules()[0]
        assert (r.user_id, r.kind, r.genres, r.min_gb) == (LENA, "movie", ["Horror"], 12.5)
        assert "Lena" in (await w.admin.get("/zustand/regeln")).text
        for bad in ({"wer": "77"}, {"art": "x"}, {"gb": "-3"}, {"gb": "viel"}, {"gb": "nan"}):
            assert "passt nicht" in (await w.admin.post("/zustand/regeln", bad)).text
        await w.admin.post(f"/zustand/regeln/{r.id}/weg")
        assert not w.hub.approvals.rules()
        await w.admin.post("/zustand/nachfragen", {"tage": "5", "hoechstens": "2", "nach": "9"})
        from arrbot.core import watchask
        s = watchask.load(w.hub.rules)
        assert (s.on, s.every, s.max, s.after) == (False, 5, 2, 9)
        assert "Zahlen" in (await w.admin.post("/zustand/nachfragen", {"tage": "0", "hoechstens": "2", "nach": "9"})).text

    go(t)


def test_say_links_to_the_page(go):
    async def t(w):
        from arrbot.ai.tooltypes import View

        async def ask(chat, uid, text):
            w.hub.tools._outbox[uid] = [View(uid, "stats"), View(uid, "html", arg="<b>Groß</b>")]
            from arrbot.core.hub import Answer
            return Answer("")
        w.hub.ask = ask
        html = (await w.admin.post("/sagen", {"text": "zeig die Statistik"})).text
        assert 'href="/zustand/verbrauch"' in html and "<b>Groß</b>" in html

    go(t)


def test_usenet_server_out_of_reach(go):
    async def t(w):
        import time
        w.world.sab_warnings = [{"type": "WARNING", "text": "Verbindung fehlgeschlagen: timed out 13@news.example.nl:563", "time": time.time() - 9000}]
        assert "erreicht" not in (await w.admin.get("/zustand")).text  # long over
        w.world.sab_warnings[0]["time"] = time.time() - 30
        html = (await w.admin.post("/zustand/pruefen")).text
        assert "SABnzbd erreicht news.example.nl nicht" in html and "neu zu starten" in html and "13@" not in html
        w.world.start("radarr", w.world.movies[w.world.ids["Rote Erde"]], "Rote.Erde.1080p", size=9)  # it does load: no alarm
        w.hub.condition.forget()
        assert "SABnzbd erreicht" not in (await w.admin.get("/zustand/teil")).text

    go(t)


def test_missing_folder_names_the_series_and_mixed_library(go):
    async def t(w):
        s = w.world.shows[w.world.ids["Hafenlichter"]]
        s["path"] = "/media/alt/tv/Hafenlichter"
        w.world.warnings["sonarr"] = [{"source": "RootFolderCheck", "type": "error", "message": "Missing root folder: /media/alt/tv"}]
        w.world.unmapped["sonarr"] = [{"name": f"Serie.S01E{i:02}.German.1080p.WEB.x264-GRP", "path": "/tv/x"} for i in range(25)] + [{"name": "Alte Serie", "path": "/tv/y"}]
        html = (await w.admin.get("/zustand")).text
        assert "1 Titel zeigt noch darauf: Hafenlichter." in html and "Zuerst nachsehen, wo die Dateien liegen" in html
        assert "25 Download-Ordner liegen in der Bibliothek" in html and "fertig/serien" in html

    go(t)


def stuck_book(w, *files, message="Couldn't find similar book for x.epub"):
    w.world.book(701, "Die Flüsse: Roman", "Ben Beispiel")
    b = w.world.books[701]
    w.world.queue["chaptarr"] = [{"id": 9, "bookId": 701, "authorId": 5, "downloadId": "nzo9", "size": 100, "sizeleft": 0, "status": "completed", "book": b, "author": b["author"],
                                  "trackedDownloadState": "importPending", "trackedDownloadStatus": "warning", "statusMessages": [{"title": "x", "messages": [message]}]}]
    w.world.book_import = [{"path": f"/downloads/books/{n}", "quality": {"quality": {"id": 3}}, "book": {"id": known} if known else None, "rejections": []} for n, known in files]


def test_stuck_book_says_why_and_is_taken_over(go):
    async def t(w):
        w.hub.tools.chaptarr or pytest.skip("ohne Chaptarr")
        stuck_book(w, ("Ben Beispiel - 01 Die Flüsse.epub", None), ("Ben Beispiel - 02 Schwarzer Mond.epub", None), ("Ben Beispiel - 03.epub", 999))
        html = (await w.admin.get("/downloads")).text
        assert "Buch nicht sicher erkannt" in html and "Meldung: Couldn&#39;t find similar" in html and "Problem beim Download" not in html and "/activity/queue" in html
        assert "nicht dein Titel" in (await w.lena.post("/downloads/nzo9/uebernehmen")).text
        r = await w.admin.post("/downloads/nzo9/uebernehmen")
        assert "Chaptarr übernimmt" in r.text
        (_, cmd), = [c for c in w.world.commands if c[0] == "chaptarr"]
        assert [(f["path"], f["bookId"], f["downloadId"]) for f in cmd["files"]] == [("/downloads/books/Ben Beispiel - 01 Die Flüsse.epub", 701, "nzo9")]  # not the other volumes
        stuck_book(w, ("a.epub", None), ("b.epub", None), message="Something new")
        w.site.view.forget()
        assert "Fertig geladen, aber Chaptarr übernimmt es nicht" in (await w.admin.get("/downloads")).text
        assert "eindeutig" in (await w.admin.post("/downloads/nzo9/uebernehmen")).text
        assert "eine andere wird gesucht" in (await w.admin.post("/downloads/nzo9/andere")).text and not w.world.queue["chaptarr"]

    go(t)
