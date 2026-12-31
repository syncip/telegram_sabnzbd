"""The web page against the fake household: a browser with cookies, htmx and CSRF token."""

import asyncio
import re

import httpx

from arrbot.core.db import Database
from arrbot.core.hub import Hub
from arrbot.core.settings import Settings
from arrbot.sources.plex import Account
from arrbot.core.state import utcnow
from arrbot.web.server import Site, create_app

from .fakeworld import FakeAI, FakeWorld, config

ADMIN, LENA = 1, 2
PASSWORD = "sehr-geheim"


class Browser:
    def __init__(self, app, host="10.0.0.5"):
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app, client=(host, 1234)), base_url="http://web")
        self.csrf = ""

    async def get(self, url, hx=False, **kw):
        r = await self.http.get(url, headers={"HX-Request": "true", **kw} if hx else kw)
        if m := re.search(r'"X-CSRF":"([^"]+)"', r.text):
            self.csrf = m[1]
        return r

    async def post(self, url, data=None, hx=True, csrf=None, **headers):
        h = {"X-CSRF": self.csrf if csrf is None else csrf, **({"HX-Request": "true"} if hx else {}), **headers}
        return await self.http.post(url, data=data or {}, headers=h)

    async def login(self, name, password=PASSWORD):
        r = await self.post("/anmelden", {"login": name, "password": password}, hx=False)
        if r.status_code == 303:
            await self.get("/ich")
        return r


class Web:
    """hub + site + app; `run(fn)` starts it, `fn(web)` is the test."""

    def __init__(self, tmp_path, monkeypatch, ai=None, **cfg):
        self.world = FakeWorld()
        self.world.install(monkeypatch)
        self.ai = FakeAI(ai or (lambda s, p: "{}"))
        monkeypatch.setattr("arrbot.core.hub.make_provider", lambda _c: self.ai)
        self.path, self.cfg = tmp_path, cfg
        self.wait = 30.0  # seconds a page waits for slow work; tests want the result

    def run(self, fn, start=False, accounts=True):
        async def go():
            db = Database(str(self.path))
            self.site = Site(Settings(str(self.path), {}), db)
            self.site.patience = 0
            self.hub = Hub(config(self.path, **self.cfg), db)
            self.hub.report.wait = self.hub.twice.wait = self.hub.condition.wait = self.wait
            self.app = create_app(self.site)
            self.site.attach(self.hub)
            self.users = self.hub.users
            if start:
                await self.hub.start()
                await self.hub.clock.stop()
            if accounts:
                self.users.touch_name(ADMIN, "Martin")
                self.users.touch_name(LENA, "Lena")
                self.hub.accounts.set_login(ADMIN, "martin", PASSWORD)
                self.hub.accounts.set_login(LENA, "lena", PASSWORD)
                self.admin, self.lena = Browser(self.app), Browser(self.app, "10.0.0.6")
                assert (await self.admin.login("martin")).status_code == 303
                assert (await self.lena.login("lena")).status_code == 303
            try:
                await fn(self)
            finally:
                await self.hub.stop()
                db.close()

        asyncio.run(go())

    def link_plex(self):
        for uid, tok in ((ADMIN, "tok-admin"), (LENA, "tok-lena")):
            self.hub.plex_store.save(Account(uid, tok, f"plex{uid}", "http://plex:32400", tok, "maschine", "Regal", utcnow().isoformat()))
