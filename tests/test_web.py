"""Every page of the web interface: who gets in, what is shown, what may be changed."""

import os
import re

import pytest

from arrbot.config import WEB_ADMIN

from .webworld import ADMIN, LENA, PASSWORD, Browser, Web

PAGES = ("/", "/wuensche", "/bibliothek", "/bibliothek?art=buch", "/bibliothek?stand=fehlt", "/downloads", "/kalender", "/meldungen", "/ich", "/neu",
         "/ich/vorlieben", "/teil/uebersicht", "/teil/fuss", "/teil/downloads")
ADMIN_PAGES = ("/zustand", "/zustand/teil", "/zustand/verbrauch", "/zustand/monat", "/zustand/aktivitaet", "/zustand/aktivitaet?art=users&tage=30&wer=2",
               "/zustand/regeln", "/zustand/protokoll", "/zustand/version", "/indexer", "/abgleich", "/aufraeumen", "/aufraeumen?liste=doppelt", "/aufraeumen?liste=nie", "/nutzer", "/nutzer/1", "/nutzer/2", "/nutzer/standard", "/einstellungen", "/einstellungen/radarr?neu=1", "/einstellungen/telegram", "/einstellungen/plan", "/einstellungen/medien/stand")


def test_every_page_renders(tmp_path, monkeypatch):
    web = Web(tmp_path, monkeypatch)

    async def go(w):
        w.hub.store.track("radarr", w.world.ids["Das letzte Stellwerk"], "Das letzte Stellwerk (2023)", LENA)
        w.world.start("radarr", w.world.movies[w.world.ids["Nordlicht"]], "Nordlicht.2024.German.1080p")
        for url in PAGES + ADMIN_PAGES:
            r = await w.admin.get(url)
            assert r.status_code == 200, (url, r.text[-600:])
            assert "Traceback" not in r.text
        for kind, t in (("movie", "Nachtfähre"), ("movie", "Rote Erde"), ("series", "Hafenlichter"), ("series", "Station Arktis")):
            r = await w.admin.get(f"/titel/{kind}/{w.world.ids[t]}")
            assert r.status_code == 200 and t in r.text
        for url in PAGES:
            assert (await w.lena.get(url)).status_code == 200, url
        for url in ADMIN_PAGES:
            assert (await w.lena.get(url)).status_code == 403, url
        assert "/einstellungen" not in (await w.lena.get("/")).text  # not even in the menu
        r = await w.admin.get("/")
        assert r.headers["content-security-policy"] and r.headers["cache-control"] == "no-store"
        assert "Nordlicht" in r.text and "Hafenlichter" in r.text
        assert "Das letzte Stellwerk" in (await w.lena.get("/wuensche")).text  # her own
        assert "Rote Erde" not in (await w.lena.get("/wuensche")).text
        assert (await w.admin.get("/gibtsnicht")).status_code == 404

    web.run(go)


def test_nobody_gets_in_without_login(tmp_path, monkeypatch):
    async def go(w):
        b = Browser(w.app)
        for url in PAGES + ADMIN_PAGES:
            r = await b.get(url)
            assert r.status_code == 303 and r.headers["location"].startswith("/anmelden"), url
        assert (await b.get("/teil/fuss", hx=True)).headers["hx-redirect"] == "/anmelden"
        assert (await b.post("/suchen/alle")).status_code == 204
        assert not w.world.commands
        # logged in, but without or with a foreign token
        r = await w.admin.post("/suchen/alle", csrf="falsch", hx=False)
        assert r.status_code == 403 and not w.world.commands
        assert (await w.admin.post("/suchen/alle", **{"Sec-Fetch-Site": "cross-site"})).status_code == 403
        # the start page of the set-up is closed once there is an account
        r = await b.post("/einrichten", {"login": "dieb", "password": PASSWORD, "again": PASSWORD}, hx=False)
        assert r.headers["location"] == "/" and "dieb" not in w.hub.accounts.all().values()
        # open redirect
        r = await b.post("/anmelden", {"login": "martin", "password": PASSWORD, "weiter": "//boese.example"}, hx=False)
        assert r.headers["location"] == "/"
        c = r.headers["set-cookie"].lower()
        assert "httponly" in c and "samesite=lax" in c

    Web(tmp_path, monkeypatch).run(go)


def test_wrong_passwords_and_blocked_users(tmp_path, monkeypatch):
    async def go(w):
        b = Browser(w.app, "10.0.0.9")
        for _ in range(5):
            assert (await b.login("lena", "falsch-falsch")).status_code == 401
        r = await b.login("lena")  # even the right one has to wait now
        assert r.status_code == 401 and "warten" in r.text
        assert (await w.lena.get("/")).status_code == 200
        await w.admin.post(f"/nutzer/{LENA}/rolle", {"was": "sperren"})
        assert (await w.lena.get("/")).status_code == 303  # out at once
        assert (await w.admin.post(f"/nutzer/{ADMIN}/rolle", {"was": "weg"})).status_code == 200
        assert w.users.is_admin(ADMIN)

    Web(tmp_path, monkeypatch).run(go)


def test_first_start_and_invitation(tmp_path, monkeypatch):
    async def go(w):
        b = Browser(w.app)
        assert (await b.get("/")).headers["location"] == "/einrichten"
        r = await b.post("/einrichten", {"login": "Chef", "password": "kurz", "again": "kurz"}, hx=False)
        assert r.status_code == 400 and "mindestens 8" in r.text
        r = await b.post("/einrichten", {"login": "Chef", "password": PASSWORD, "again": PASSWORD}, hx=False)
        assert r.headers["location"] == "/einstellungen/radarr?neu=1"
        assert (await b.get("/einstellungen")).status_code == 200
        r = await b.post("/nutzer", {"name": "Oma"})
        url = re.search(r'value="http://web(/einladung/[^"]+)"', r.text)[1]
        o = Browser(w.app, "10.0.0.7")
        assert "Oma" in (await o.get(url)).text
        r = await o.post(url, {"login": "oma", "password": PASSWORD, "again": PASSWORD}, hx=False)
        assert r.headers["location"] == "/"
        await o.get("/ich")
        assert (await o.get("/")).status_code == 200 and (await o.get("/nutzer")).status_code == 403
        assert (await Browser(w.app).get(url)).status_code == 404  # only once
        uid = next(u.id for u in w.users.users.values() if u.name == "Oma")
        assert uid > WEB_ADMIN
        await b.post(f"/nutzer/{uid}/rolle", {"was": "weg"})
        assert (await o.get("/")).status_code == 303 and uid not in w.hub.accounts.all()

    Web(tmp_path, monkeypatch).run(go, accounts=False)


def test_user_limits_are_saved(tmp_path, monkeypatch):
    async def go(w):
        r = await w.admin.post(f"/nutzer/{LENA}", {"name": "Lena", "qualitaet": "1080", "filme_woche": "3", "staffeln_monat": "0", "buecher_monat": "",
                                                   "tag": "10", "delete_own": "on", "freigabe": "on"})
        assert r.headers.get("hx-redirect") == "/nutzer"
        u = w.users.users[LENA]
        assert u.limits == {"filme_woche": 3, "staffeln_monat": 0, "tag": 10} and u.quality == 1080 and u.perms == ["delete_own"]
        assert w.hub.approvals.applies(LENA, "movie")
        page = (await w.admin.get("/nutzer")).text
        assert "0 von 3 Filme pro Woche" in page
        await w.admin.post(f"/nutzer/{LENA}", {"name": "Lena", "qualitaet": "0", "tag": "x"})
        assert u.quality == 1080  # nothing is saved with a mistake in it
        await w.admin.post(f"/nutzer/{LENA}", {"name": "Lena", "qualitaet": "0"})
        assert u.limits == {} and not u.perms and not w.hub.approvals.applies(LENA, "movie")
        assert (await w.lena.post(f"/nutzer/{LENA}", {"qualitaet": "0"}, hx=False)).status_code == 403

    Web(tmp_path, monkeypatch).run(go)


def test_settings_never_show_keys_and_are_tested(tmp_path, monkeypatch):
    async def go(w):
        s = w.site.settings
        r = await w.admin.post("/einstellungen/radarr", {"RADARR_URL": "radarr", "RADARR_API_KEY": "geheimer-schluessel"})
        assert r.headers["hx-redirect"] == "/einstellungen/radarr?ok=1" and w.site.changed.is_set()
        assert s.get("RADARR_URL") == "http://radarr" and s.get("RADARR_API_KEY") == "geheimer-schluessel"
        assert "geheimer-schluessel" not in (await w.admin.get("/einstellungen/radarr")).text
        await w.admin.post("/einstellungen/radarr", {"RADARR_URL": "radarr", "RADARR_API_KEY": ""})
        assert s.get("RADARR_API_KEY") == "geheimer-schluessel"  # empty: unchanged
        assert "antwortet" in (await w.admin.post("/einstellungen/radarr/test", {"RADARR_URL": "http://radarr"})).text
        w.world.down.add("radarr")
        assert "bad" in (await w.admin.post("/einstellungen/radarr/test", {"RADARR_URL": "http://radarr"})).text
        r = await w.admin.post("/einstellungen/plan", {"SEARCH_PLAN": "jede Minute", "AUTOPILOT": "on"})
        assert "verstehe ich nicht" in r.text and not s.has("SEARCH_PLAN")
        assert os.name == "nt" or (tmp_path / "settings.json").stat().st_mode & 0o077 == 0
        assert (await w.lena.post("/einstellungen/radarr", {"RADARR_URL": "http://boese"}, hx=False)).status_code == 403
        assert s.get("RADARR_URL") == "http://radarr"

    Web(tmp_path, monkeypatch).run(go)


def test_messages_with_buttons(tmp_path, monkeypatch):
    async def go(w):
        await w.hub.say(LENA, "❓ Soll das <b>weg</b>?", [[("🗑 Löschen", f"n:rm:radarr:{w.world.ids['Rote Erde']}"), ("Okay", "n:ok")]])
        page = (await w.lena.get("/meldungen")).text
        assert "&lt;b&gt;weg&lt;/b&gt;" in page and "🗑" not in page
        mid = w.hub.db.messages(LENA)[0]["id"]
        assert (await w.admin.post(f"/meldungen/{mid}", {"data": "n:ok"}, hx=False)).status_code == 404  # not the admin's
        assert (await w.lena.post(f"/meldungen/{mid}", {"data": "u:ok:2"}, hx=False)).status_code == 409  # not in the message
        r = await w.lena.post(f"/meldungen/{mid}", {"data": f"n:rm:radarr:{w.world.ids['Rote Erde']}"})
        assert "nur der Admin" in r.text and w.world.ids["Rote Erde"] in w.world.movies
        await w.hub.say(ADMIN, "Weg damit?", [[("Ja", f"n:rm:radarr:{w.world.ids['Rote Erde']}")]])
        mid = w.hub.db.messages(ADMIN)[0]["id"]
        r = await w.admin.post(f"/meldungen/{mid}", {"data": f"n:rm:radarr:{w.world.ids['Rote Erde']}"})
        data = re.search(r'"(f:[^"]+)"', r.text.replace("&#34;", '"'))[1]  # the question comes in its place
        await w.admin.post(f"/meldungen/{mid}", {"data": data})
        assert w.world.ids["Rote Erde"] not in w.world.movies

    Web(tmp_path, monkeypatch).run(go)


@pytest.mark.parametrize("host", ["radarr", "sonarr", "sab", "api.themoviedb.org", "chaptarr"])
def test_a_service_that_is_down_breaks_no_page(tmp_path, monkeypatch, host):
    async def go(w):
        w.world.down.add(host)
        for url in PAGES + ADMIN_PAGES:
            r = await w.admin.get(url)
            assert r.status_code == 200, (url, r.text[-400:])

    Web(tmp_path, monkeypatch).run(go)


def test_restart_page(tmp_path, monkeypatch):
    async def go(w):
        w.site.hub = None
        r = await w.admin.get("/")
        assert r.status_code == 503 and "Startet neu" in r.text
        w.site.hub = w.hub

    Web(tmp_path, monkeypatch).run(go)


def test_posters(tmp_path, monkeypatch):
    async def go(w):
        i = w.world.ids["Das letzte Stellwerk"]
        assert f'src="/bild/movie/{i}"' in (await w.lena.get(f"/titel/movie/{i}")).text
        r = await w.lena.get(f"/bild/movie/{i}")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert (await w.lena.get(f"/bild/series/{w.world.ids['Hafenlichter']}")).status_code == 200
        w.world.no_poster.add(i)  # Radarr has none: from where Radarr knows it, else nothing (the page shows the title instead)
        w.world.movies[i]["images"] = [{"coverType": "poster", "remoteUrl": "https://image.tmdb.org/t/p/original/a.jpg"}]
        w.site.view.forget()
        r = await w.lena.get(f"/bild/movie/{i}")
        assert r.status_code == 302 and r.headers["location"] == "https://image.tmdb.org/t/p/w342/a.jpg"
        w.world.movies[i]["images"] = []
        w.site.view.forget()
        assert (await w.lena.get(f"/bild/movie/{i}")).status_code == 404
        w.lena.http.cookies.clear()
        assert (await w.lena.get(f"/bild/movie/{i}")).status_code != 200

    Web(tmp_path, monkeypatch).run(go)
