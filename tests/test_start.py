"""Start with the web page: first start without any settings, restart after saving, a broken setting, moving an account to Telegram."""

import asyncio
import json
import signal
import socket

import httpx
import pytest

from arrbot import __main__ as main
from arrbot.config import WEB_ADMIN
from arrbot.core.db import Database
from arrbot.core.rekey import rekey
from arrbot.core.settings import Settings

from .fakeworld import FakeAI, FakeWorld

PW = {"login": "chef", "password": "sehr-geheim", "again": "sehr-geheim"}


@pytest.fixture
def served(tmp_path, monkeypatch):
    """serve() on a free port with a real HTTP client; everything else is the fake household."""
    for k in ("RADARR_URL", "RADARR_API_KEY", "TELEGRAM_BOT_TOKEN", "ADMIN_USER_ID", "LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    FakeWorld().install(monkeypatch)
    monkeypatch.setattr("arrbot.core.hub.make_provider", lambda _c: FakeAI(lambda s, p: "{}"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    def run(fn):
        async def go():
            task = asyncio.create_task(main.serve(str(tmp_path), port))
            http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", transport=httpx.AsyncHTTPTransport())
            try:
                for _ in range(100):
                    try:
                        await http.get("/anmelden")
                        break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.05)
                await fn(http)
            finally:
                await http.aclose()
                signal.raise_signal(signal.SIGTERM)  # docker stop
                await asyncio.wait_for(task, 15)

        asyncio.run(go())

    return run


async def ready(http, url="/"):
    for _ in range(100):
        r = await http.get(url)
        if r.status_code != 503:
            return r
        await asyncio.sleep(0.05)
    raise AssertionError("does not come back")


def token(r):
    return r.text.split('"X-CSRF":"')[1].split('"')[0]


def test_first_start_settings_restart_stop(tmp_path, monkeypatch, served):
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "aus-compose")

    async def go(http):
        r = await ready(http)
        assert r.headers["location"] == "/einrichten"
        page = (await http.get("/einrichten")).text
        assert "docker-compose.yml übernommen" in page and "aus-compose" not in page
        assert (await http.post("/einrichten", data=PW)).status_code == 303
        page = await ready(http, "/einstellungen/radarr?neu=1")
        assert "Schritt 1 von" in page.text
        h = {"X-CSRF": token(page), "HX-Request": "true"}
        r = await http.post("/einstellungen/radarr", data={"RADARR_URL": "http://radarr:7878", "RADARR_API_KEY": "k"}, headers=h)
        assert r.headers["hx-redirect"] == "/einstellungen/radarr?ok=1"
        r = await http.get("/bibliothek?art=film")  # at once: the answer waited for the restart
        assert "Nachtfähre" in r.text  # still logged in, now with Radarr
        # a broken token must not take the page away
        r = await http.post("/einstellungen/telegram", data={"TELEGRAM": "on", "TELEGRAM_BOT_TOKEN": "123:falsch", "ADMIN_USER_ID": "4711"}, headers=h)
        assert "Nicht gespeichert" in r.text and "Token" in r.text
        r = await http.post("/einstellungen/telegram", data={"TELEGRAM": "on", "TELEGRAM_BOT_TOKEN": "123:falsch", "ADMIN_USER_ID": "4711", "trotzdem": "1"}, headers=h)
        assert "hx-redirect" in r.headers, r.text
        await asyncio.sleep(0.3)
        r = await ready(http, "/einstellungen")
        assert r.status_code == 200, r.headers
        assert json.loads((tmp_path / "users.json").read_text())["users"]["4711"]["role"] == "admin"

    served(go)
    db = Database(str(tmp_path))
    assert db.get("admin_id") == 4711
    db.close()


def test_a_crash_at_start_shows_the_reason(tmp_path, monkeypatch, served):
    real, fails = main.Hub, [1]

    def hub(cfg, db):
        if fails:
            fails.pop()
            raise RuntimeError("kaputt")
        return real(cfg, db)

    monkeypatch.setattr(main, "Hub", hub)

    async def go(http):
        r = await http.get("/")
        assert r.status_code == 503 and "kaputt" in r.text

    served(go)


def test_old_mode_without_web(monkeypatch, tmp_path):
    monkeypatch.setenv("WEB", "0")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        main.main()


def test_rekey_moves_everything(tmp_path):
    old, new = WEB_ADMIN + 5, 4711
    (tmp_path / "users.json").write_text(json.dumps({"users": {str(old): {"id": old, "name": "Oma", "role": "user", "limits": {"filme_woche": 3}}}}))
    (tmp_path / "state.json").write_text(json.dumps({"tracked": {"radarr:1": {"chat_ids": [old, 7], "arr_id": 1}}, "chats": {str(old): {"x": 1}}}))
    db = Database(str(tmp_path))
    db.message(old, "Hallo", [], "plain", [])
    db.close()
    rekey(str(tmp_path), old, new)
    u = json.loads((tmp_path / "users.json").read_text())["users"]
    assert set(u) == {"4711"} and u["4711"]["limits"] == {"filme_woche": 3} and u["4711"]["id"] == new
    s = json.loads((tmp_path / "state.json").read_text())
    assert s["tracked"]["radarr:1"] == {"chat_ids": [new, 7], "arr_id": 1} and s["chats"] == {"4711": {"x": 1}}
    db = Database(str(tmp_path))
    assert len(db.messages(new)) == 1 and not db.messages(old)
    db.close()
    with pytest.raises(ValueError):
        rekey(str(tmp_path), 7, 8)


def test_settings_page_over_compose(tmp_path):
    env = {"RADARR_URL": "http://alt:7878", "RADARR_API_KEY": "a", "OPENAI_API_KEY": "o", "LLM_PROVIDER": "openai"}
    s = Settings(str(tmp_path), env)
    assert s.get("RADARR_URL") == "http://alt:7878" and s.from_env("RADARR_URL") and s.has("LLM_API_KEY")
    s.save({"RADARR_URL": "http://neu:7878"})
    assert Settings(str(tmp_path), env).merged()["RADARR_URL"] == "http://neu:7878" and not s.from_env("RADARR_URL")
    assert Settings(str(tmp_path), env).merged()["RADARR_API_KEY"] == "a"
