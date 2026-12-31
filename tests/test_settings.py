"""Everything can be set on the page, every connection is asked before saving, the first account is the admin, Telegram by link."""

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest

from arrbot import __main__ as main
from arrbot.config import WEB_ADMIN, load_config
from arrbot.core.db import Database
from arrbot.core.settings import CONTAINER, ELSEWHERE, FIELDS, GROUPS, Settings
from arrbot.web import probe

from . import test_start
from .test_start import PW, ready, token
from .webworld import ADMIN, LENA, PASSWORD, Browser, Web

served = test_start.served  # the fixture


def test_every_compose_setting_is_on_the_page():
    names = set(re.findall(r"^      ([A-Z][A-Z_]+):", Path("docker-compose.yml").read_text(encoding="utf-8"), re.M))
    assert not names - set(FIELDS) - CONTAINER - ELSEWHERE
    used = set(re.findall(r'_env(?:\.number)?\("([A-Z_]+)"', Path("arrbot/config.py").read_text(encoding="utf-8")))
    assert not used - set(FIELDS) - ELSEWHERE - {"DATA_DIR"}


def test_defaults_on_the_page_are_the_real_ones():
    """What the page shows for an empty setting is what the program does."""
    shown = load_config({n: f.default for n, f in FIELDS.items() if f.default}, lenient=True)
    assert shown == load_config({}, lenient=True)


def test_save_asks_first(tmp_path, monkeypatch):
    async def go(w):
        s, url = w.site.settings, "/einstellungen/radarr"
        good = {"RADARR_URL": "http://radarr", "RADARR_API_KEY": "k"}
        w.world.down.add("radarr")
        r = await w.admin.post(url, good)
        assert "Nicht gespeichert" in r.text and "Stimmen Adresse und Port?" in r.text and not s.own
        await w.admin.post(url, {**good, "trotzdem": "1"})
        assert s.get("RADARR_URL") == "http://radarr"
        w.world.down.clear()
        r = await w.admin.post(url, {**good, "RADARR_QUALITY_PROFILE": "Gibt es nicht"})
        assert "Gibt es nicht" in r.text and not s.has("RADARR_QUALITY_PROFILE")
        r = await w.admin.post(url, {**good, "RADARR_ROOT_FOLDER": "/woanders"})
        assert "/woanders" in r.text and not s.has("RADARR_ROOT_FOLDER")
        r = await w.admin.post(url, {**good, "RADARR_ROOT_FOLDER": "/movies/"})
        assert r.headers["hx-redirect"].endswith("ok=1")
        r = await w.admin.post(url + "?neu=1", good)
        assert r.headers["hx-redirect"] == "/einstellungen/sonarr?neu=1"
        # the test brings profiles and folders for the drop-downs
        r = await w.admin.post(url + "/test", good)
        assert 'data-fuer="RADARR_QUALITY_PROFILE"' in r.text and '<option value="/movies">' in r.text and "b ok" in r.text
        r = await w.admin.post(url + "/test", {"RADARR_URL": "http://sonarr", "RADARR_API_KEY": "k"})
        assert "läuft sonarr, nicht Radarr" in r.text
        # taking it out again needs no test
        r = await w.admin.post(url, {"RADARR_URL": "", "weg_RADARR_API_KEY": "on"})
        assert "hx-redirect" in r.headers and not s.has("RADARR_API_KEY")
        assert "Noch nicht eingerichtet" in (await w.admin.get(url + "/stand")).text
        r = await w.admin.post("/einstellungen/plan", {"POLL_INTERVAL_SECONDS": "1", "AUTOPILOT": "on"})
        assert "mindestens 10" in r.text
        await w.admin.post("/einstellungen/telegram", {"TELEGRAM": "on", "ADMIN_NOTICES": "alles"})
        assert not w.hub.inbox.quiet
        for path in ("", "/stand", "/test"):
            f = w.lena.post if path == "/test" else w.lena.get
            assert (await f(url + path, hx=False)).status_code == 403

    Web(tmp_path, monkeypatch).run(go)


@pytest.mark.parametrize("answer,text", [
    (httpx.Response(401, json={"error": "Unauthorized"}), "API-Schlüssel stimmt nicht"),
    (httpx.Response(200, text="<html>Router</html>"), "etwas anderes als"),
    (httpx.Response(200, json=[]), "etwas anderes als"),
])
@pytest.mark.parametrize("key", ["radarr", "sonarr", "chaptarr"])
def test_wrong_answers_are_explained(monkeypatch, key, answer, text):
    async def send(self, request, **kw):
        return httpx.Response(answer.status_code, content=answer.content, headers=answer.headers, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    g = next(g for g in GROUPS if g.key == key)
    res = asyncio.run(probe.probe(g, {f"{key.upper()}_URL": "http://x", f"{key.upper()}_API_KEY": "k"}))
    assert res.state == "bad" and text in res.text


def test_missing_and_localhost():
    g = {g.key: g for g in GROUPS}
    assert probe.missing(g["radarr"], {"RADARR_URL": "http://x"}).text == "Es fehlt noch: API-Schlüssel."
    assert probe.missing(g["radarr"], {}).text == "Noch nicht eingerichtet."
    assert "Es fehlt noch: Adresse" in probe.missing(g["radarr"], {"RADARR_API_KEY": "k"}).text
    assert probe.missing(g["ki"], {"LLM_PROVIDER": "openai", "LLM_BASE_URL": "http://ollama"}) is None
    assert probe.missing(g["ki"], {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "x"}) is None
    assert probe.missing(g["ki"], {}).state == "leer"
    assert "Container selbst" in probe.away("Radarr", "http://localhost:7878")


def test_first_account_is_the_admin_and_nobody_after(tmp_path, monkeypatch, served):
    monkeypatch.delenv("ALLOWED_USER_IDS", raising=False)

    async def go(http):
        assert (await http.post("/einrichten", data=PW)).status_code == 303
        page = await http.get("/nutzer")
        assert page.status_code == 200
        thief = httpx.AsyncClient(base_url=http.base_url, transport=httpx.AsyncHTTPTransport())
        r = await thief.post("/einrichten", data={**PW, "login": "dieb"})
        assert r.headers["location"] == "/" and (await thief.get("/nutzer")).status_code == 303
        await thief.aclose()

    served(go)
    db = Database(str(tmp_path))
    assert db.get("admin_id") == WEB_ADMIN and len(db.all("SELECT * FROM accounts")) == 1
    db.close()


def test_telegram_by_link(tmp_path, monkeypatch):
    async def go(w):
        b = Browser(w.app)
        await b.post("/einrichten", {"login": "Chef", "password": PASSWORD, "again": PASSWORD}, hx=False)
        await b.get("/ich")
        assert "sobald der Bot läuft" in (await b.post("/ich/telegram")).text
        w.hub.telegram = type("Bot", (), {"username": "haus_bot"})()
        r = await b.post("/ich/telegram")
        code = re.search(r"https://t\.me/haus_bot\?start=([\w-]+)", r.text)[1]
        assert (await b.get("/ich/telegram?wartet=1", hx=True)).status_code == 204
        assert w.site.link_telegram("falsch", 555) is None and not w.site.moves
        assert "Verbunden" in w.site.link_telegram(code, 555)
        assert w.site.moves == [(WEB_ADMIN, 555)]
        assert w.site.link_telegram(code, 666) is None  # only once
        # somebody who is a user already, or blocked
        code = w.site.telegram_code(WEB_ADMIN)
        w.users.set_role(777, "user", "Lena")
        assert "gehört schon zu Lena" in w.site.link_telegram(code, 777)
        w.users.set_role(777, "blocked")
        assert "geht nicht" in w.site.link_telegram(w.site.telegram_code(WEB_ADMIN), 777)
        assert len(w.site.moves) == 1

    Web(tmp_path, monkeypatch, admin_id=WEB_ADMIN).run(go, accounts=False)


def test_admin_stays_admin_after_connecting_and_without_an_id(tmp_path, monkeypatch, served):
    sites = []
    real = main.services

    async def services(site, data_dir):
        sites.append(site)
        await real(site, data_dir)

    monkeypatch.setattr(main, "services", services)

    async def go(http):
        await http.post("/einrichten", data=PW)
        h = {"X-CSRF": token(await http.get("/ich")), "HX-Request": "true"}
        site = sites[0]
        old = site.hub
        assert "Verbunden" in site.link_telegram(site.telegram_code(WEB_ADMIN), 4711)
        for _ in range(100):
            if site.hub not in (None, old):
                break
            await asyncio.sleep(0.05)
        assert "verbunden" in (await ready(http, "/ich/telegram?wartet=1")).text  # same session, new id
        assert (await http.get("/nutzer")).status_code == 200
        # the id is written nowhere in the settings: the next restart keeps it
        r = await http.post("/einstellungen/system", data={"TZ": "Europe/Berlin", "DISK_WARN_GB": "70"}, headers=h)
        assert "hx-redirect" in r.headers, r.text
        assert (await http.get("/nutzer")).status_code == 200 and site.hub.cfg.admin_id == 4711 and site.hub.cfg.disk_warn_gb == 70

    served(go)
    users = json.loads((tmp_path / "users.json").read_text())["users"]
    assert set(users) == {"4711"} and users["4711"]["role"] == "admin"
    assert "ADMIN_USER_ID" not in Settings(str(tmp_path), {}).own


def test_bot_understands_the_link(tmp_path):
    """/start <code> reaches the page also from somebody the bot does not know."""
    from telegram.ext import CommandHandler

    from arrbot.bot.app import build_app
    from arrbot.core.hub import Hub

    from .fakeworld import config

    h = Hub(config(tmp_path), Database(str(tmp_path)))
    app = build_app(h)
    first = next(x for x in app.handlers[0] if isinstance(x, CommandHandler))
    said, got = [], []
    h.on_link = lambda code, uid: got.append((code, uid)) or ("Verbunden." if code == "gut" else None)

    async def reply(text, **_):
        said.append(text)

    def update(uid):
        return type("U", (), {"effective_user": type("P", (), {"id": uid, "full_name": "Neu", "first_name": "Neu", "username": None})(),
                              "effective_message": type("M", (), {"reply_text": staticmethod(reply)})()})()

    async def go():
        await first.callback(update(99), type("C", (), {"args": ["gut"]})())
        await first.callback(update(98), type("C", (), {"args": ["alt"]})())
        await h.stop()

    asyncio.run(go())
    assert got == [("gut", 99), ("alt", 98)] and said[0] == "Verbunden." and "Admin gefragt" in said[1]
    assert h.users.role(99) is None and h.users.role(98) == "pending"
    assert (ADMIN, LENA) == (1, 2)
