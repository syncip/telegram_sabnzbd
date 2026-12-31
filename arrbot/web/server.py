"""The web server: one `Site` that outlives the hub (which restarts with new settings), login check, CSRF, templates."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup
from starlette.exceptions import HTTPException

from .. import version
from ..core.accounts import Accounts
from ..core.db import Database
from ..core.hub import Hub
from ..core.overview import Overview, res_label
from ..core.settings import Settings
from ..core.users import BLOCKED, quality_label
from ..sources.arr import ArrError
from ..sources.plex import PlexError
from ..sources.sabnzbd import SabError
from . import front

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
COOKIE = "mz"
MAX_BODY = 1_000_000
LINK_MINUTES = 15
CSP = ("default-src 'self'; img-src 'self' data: https: http:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
NAV = (("/", "uebersicht", "Übersicht", False), ("/wuensche", "wuensche", "Wünsche", False),
       ("/bibliothek", "bibliothek", "Bibliothek", False), ("/downloads", "downloads", "Downloads", False),
       ("/kalender", "kalender", "Kalender", False), ("/indexer", "indexer", "Indexer", True), ("/aufraeumen", "aufraeumen", "Aufräumen", True), ("/nutzer", "nutzer", "Nutzer", True),
       ("/zustand", "zustand", "Zustand", True),
       ("/einstellungen", "einstellungen", "Einstellungen", True))


class _Missing(StrictUndefined):
    """A misspelt variable is an error; a field that Radarr or Sonarr left out is simply empty."""

    def _soft(self) -> bool:
        return isinstance(self._undefined_obj, dict)

    def __getattr__(self, name: str) -> Any:
        if name[:2] == "__":
            raise AttributeError(name)
        return self if self._soft() else self._fail_with_undefined_error()

    def __getitem__(self, _key: Any) -> Any:
        return self if self._soft() else self._fail_with_undefined_error()

    def __bool__(self) -> bool:
        return False if self._soft() else self._fail_with_undefined_error()

    def __str__(self) -> str:
        return "" if self._soft() else self._fail_with_undefined_error()

    def __eq__(self, other: object) -> bool:
        return (other is None or isinstance(other, _Missing)) if self._soft() else self._fail_with_undefined_error()

    def __iter__(self) -> Any:
        return iter(()) if self._soft() else self._fail_with_undefined_error()

    __hash__ = None  # type: ignore[assignment]


class Site:
    """What the pages need. `hub` is None while it restarts."""

    def __init__(self, settings: Settings, db: Database, secure: bool = False):
        self.settings, self.db, self.secure = settings, db, secure
        self.hub: Hub | None = None
        self.view: Overview | None = None
        self.changed = asyncio.Event()  # settings saved: the main loop restarts the hub
        self.telegram_error = ""  # why the bot is not running
        self.links: dict[str, tuple[int, float]] = {}  # code -> (uid, valid until)
        self.start_error = ""
        self.patience = 20.0  # seconds a request waits for the new hub after saving
        self.checks: dict[str, tuple[float, str, Any]] = {}  # settings group -> (when, fingerprint of the values, probe.Check)
        self.moves: list[tuple[int, int]] = []  # users that get a Telegram id, done while the hub is stopped

    @property
    def accounts(self) -> Accounts:
        if self.hub is None:
            raise Busy
        return self.hub.accounts

    def attach(self, hub: Hub) -> None:
        """A hub is there: the web page becomes one of its front ends."""
        hub.fronts.append(front.WebFront(hub, hub.accounts))
        self.hub, self.view = hub, Overview(hub)
        hub.on_link = self.link_telegram

    def restart(self) -> None:
        self.changed.set()

    async def restarted(self, old: Hub) -> None:
        """Restart and wait until the new hub is there, so that the next page works at once."""
        self.restart()
        until = asyncio.get_running_loop().time() + self.patience
        while self.hub in (None, old) and asyncio.get_running_loop().time() < until and not self.start_error:
            await asyncio.sleep(0.05)

    # ---- connecting Telegram: a link to the bot with a code that belongs to a user of the page ---------------------------
    @property
    def bot_name(self) -> str:
        """Without @; empty while the bot is not running."""
        try:
            return self.hub.telegram.username if self.hub is not None and self.hub.telegram is not None else ""
        except RuntimeError:  # not connected yet
            return ""

    def telegram_code(self, uid: int) -> str:
        code = secrets.token_urlsafe(18)
        self.links = {k: v for k, v in self.links.items() if v[0] != uid and v[1] > time.monotonic()}
        self.links[code] = (uid, time.monotonic() + LINK_MINUTES * 60)
        return code

    def link_telegram(self, code: str, tg: int) -> str | None:
        """The bot got the code from the Telegram user tg. Returns the answer, None = no such code."""
        uid, until = self.links.pop(code, (0, 0.0))
        if self.hub is None or until < time.monotonic():
            return None
        users = self.hub.users
        if users.role(tg) == BLOCKED or not users.is_allowed(uid):
            return "Das geht nicht. Frag den Admin."
        if users.is_allowed(tg):
            return f"Dieses Telegram gehört schon zu {users.name(tg)}."
        self.moves.append((uid, tg))
        asyncio.get_running_loop().call_later(1.0, self.restart)  # the answer goes out first
        return f"Verbunden mit {users.name(uid)}. Ich bin gleich für dich da."


class Busy(Exception):
    """The hub is restarting."""


class Away(Exception):
    """Not logged in."""


class Ctx:
    """One request of a logged-in user."""

    def __init__(self, request: Request, site: Site, uid: int, csrf: str):
        assert site.hub is not None and site.view is not None
        self.request, self.site, self.uid, self.csrf = request, site, uid, csrf
        self.hub, self.view, self.tools, self.users = site.hub, site.view, site.hub.tools, site.hub.users
        self.admin = self.users.is_admin(uid)

    @property
    def hx(self) -> bool:
        return self.request.headers.get("hx-request") == "true"

    async def form(self) -> Any:
        return await self.request.form()

    def may(self, perm: str) -> bool:
        return self.users.has_perm(self.uid, perm)

    def need_admin(self) -> None:
        if not self.admin:
            raise HTTPException(403, "Das darf nur der Admin.")

    def html(self, template: str, status: int = 200, **data: Any) -> HTMLResponse:
        return self.request.app.state.render(template, status, ctx=self, **data)

    def page(self, template: str, nav: str, title: str, **data: Any) -> HTMLResponse:
        return self.html(template, nav_key=nav, title=title, **data)

    def go(self, url: str) -> Response:
        """To another page, for a plain form as well as for htmx."""
        if self.hx:
            return Response(status_code=204, headers={"HX-Redirect": url})
        return RedirectResponse(url, 303)

    def note(self, text: str, ok: bool = True, refresh: str = "") -> HTMLResponse:
        """A short message at the edge of the page (htmx puts it into #hinweis). refresh: event for the page's parts."""
        r = self.html("hinweis.html", text=front.plain(text), ok=ok)
        r.headers["HX-Retarget"], r.headers["HX-Reswap"] = "#hinweis", "innerHTML"
        if refresh:
            r.headers["HX-Trigger"] = refresh
        return r


async def ctx(request: Request) -> Ctx:
    site: Site = request.app.state.site
    if site.hub is None:
        raise Busy
    s = site.accounts.session(request.cookies.get(COOKIE))
    if s is None:
        raise Away
    if request.method != "GET":
        token = request.headers.get("x-csrf") or str((await request.form()).get("csrf") or "")
        if token != s.csrf:
            raise HTTPException(403, "Die Seite ist zu alt. Bitte neu laden und noch einmal versuchen.")
    return Ctx(request, site, s.uid, s.csrf)


async def admin(c: Ctx = Depends(ctx)) -> Ctx:
    c.need_admin()
    return c


def number(v: float, digits: int = 1) -> str:
    return f"{v:.{digits}f}".replace(".", ",").removesuffix(",0")


def gb(size: float | None) -> str:
    """Bytes as text."""
    s = float(size or 0)
    if s <= 0:
        return ""
    return f"{number(s / 2**40)} TB" if s >= 2**40 else f"{number(s / 2**30)} GB" if s >= 2**30 else f"{s / 2**20:.0f} MB"


def poster(item: dict) -> str:
    """Titles of the library: through /bild (Radarr's own copy, no foreign server needed). New ones: from TMDB/TheTVDB."""
    if item.get("id") and (item.get("tmdbId") or item.get("tvdbId")):
        return f"/bild/{'series' if item.get('tvdbId') else 'movie'}/{item['id']}"
    if item.get("id") and item.get("foreignBookId"):
        return f"/bild/book/{item['id']}"
    return remote_poster(item)


def remote_poster(item: dict) -> str:
    for i in item.get("images") or []:
        if i.get("coverType") == "poster" and str(i.get("remoteUrl") or "").startswith("https://"):
            return str(i["remoteUrl"]).replace("/t/p/original/", "/t/p/w342/")
    return ""


def env_for(site: Site) -> Environment:
    e = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=True, undefined=_Missing, trim_blocks=True,
                    lstrip_blocks=True)
    e.globals.update(NAV=NAV, version=version.__version__, icon=icon, site=site, res_label=res_label, quality_label=quality_label,
                     poster=poster)
    e.filters.update(gb=gb, num=number, msg=lambda t, style="plain": Markup(front.to_html(t, style)), plain=front.plain,
                     q=lambda s: quote(str(s), safe=""))
    return e


ICONS = {
    "uebersicht": '<rect x="3" y="3" width="8" height="10"/><rect x="13" y="3" width="8" height="6"/><rect x="3" y="15" width="8" height="6"/><rect x="13" y="11" width="8" height="10"/>',
    "wuensche": '<circle cx="11" cy="11" r="7"/><path d="M21 21l-5-5M11 8v6M8 11h6"/>',
    "bibliothek": '<rect x="3" y="4" width="18" height="16" rx="1"/><path d="M8 4v16M16 4v16M3 9h5M3 15h5M16 9h5M16 15h5"/>',
    "downloads": '<path d="M12 3v12M7 10l5 5 5-5M4 20h16"/>',
    "kalender": '<rect x="3" y="5" width="18" height="16" rx="1"/><path d="M3 10h18M8 2v5M16 2v5"/>',
    "indexer": '<path d="M9 4L3 6v14l6-2 6 2 6-2V4l-6 2-6-2zM9 4v14M15 6v14"/>',
    "abgleich": '<path d="M4 8h13l-4-4M20 16H7l4 4"/>',
    "aufraeumen": '<path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6M14 11v6"/>',
    "nutzer": '<circle cx="9" cy="8" r="4"/><path d="M2 21c0-4 3-7 7-7s7 3 7 7M16 4a4 4 0 010 8M18 14c2 1 4 4 4 7"/>',
    "zustand": '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    "einstellungen": '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2.4"/><circle cx="9" cy="17" r="2.4"/>',
    "meldungen": '<path d="M6 17V10a6 6 0 0112 0v7l2 2H4zM10 21h4"/>',
    "ich": '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-7 8-7s8 3 8 7"/>',
}


def icon(name: str) -> Markup:
    return Markup('<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" '
                  f'stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">{ICONS.get(name, "")}</svg>')


def create_app(site: Site) -> FastAPI:
    @asynccontextmanager
    async def life(_: FastAPI):
        yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=life)
    app.state.site = site
    env = env_for(site)

    def render(template: str, status: int = 200, **data: Any) -> HTMLResponse:
        return HTMLResponse(env.get_template(template).render(**data), status)

    app.state.render = render

    from . import abgleich, account, admin as admin_pages, aufraeumen, doppelt, indexer, neu, pages, vorlieben, wuensche, zaehler, zustand

    for part in (account, pages, neu, admin_pages, indexer, zaehler, abgleich, aufraeumen, doppelt, wuensche, zustand, vorlieben):
        app.include_router(part.router)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def failed(request: Request, text: str, status: int) -> Response:
        if request.headers.get("hx-request") == "true":  # htmx ignores errors: show it as a hint
            r = render("hinweis.html", text=text, ok=False)
            r.headers["HX-Retarget"], r.headers["HX-Reswap"] = "#hinweis", "innerHTML"
            return r
        return render("fehler.html", status, text=text, code=status)

    @app.exception_handler(Away)
    async def away(request: Request, _: Away) -> Response:
        if request.headers.get("hx-request") == "true":
            return Response(status_code=204, headers={"HX-Redirect": "/anmelden"})
        if not site.accounts.any():
            return RedirectResponse("/einrichten", 303)
        path = request.url.path if request.method == "GET" else "/"
        return RedirectResponse("/anmelden" + (f"?weiter={quote(path)}" if path != "/" else ""), 303)

    @app.exception_handler(Busy)
    async def busy(request: Request, _: Busy) -> Response:
        if request.headers.get("hx-request") == "true":
            return Response(status_code=204)
        r = render("neustart.html", 503, text=site.start_error)
        r.headers["Retry-After"] = "3"
        return r

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, e: HTTPException) -> Response:
        text = {404: "Diese Seite gibt es nicht."}.get(e.status_code) if e.detail in ("Not Found", None) else str(e.detail)
        return failed(request, text or str(e.detail), e.status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, _: RequestValidationError) -> Response:
        return failed(request, "Diese Angabe passt nicht.", 400)

    async def service_error(request: Request, e: Exception) -> Response:
        return failed(request, front.plain(str(e)), 502)

    for kind in (ArrError, PlexError, SabError):
        app.add_exception_handler(kind, service_error)

    @app.exception_handler(Exception)
    async def crash(request: Request, e: Exception) -> Response:
        log.exception("Seite %s", request.url.path, exc_info=e)
        return failed(request, f"Da ist etwas schiefgelaufen ({type(e).__name__}). Näheres steht im Log.", 500)

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        if request.method not in ("GET", "HEAD"):
            if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
                return HTMLResponse("Anfrage von einer fremden Seite.", 403)
            if int(request.headers.get("content-length") or 0) > MAX_BODY:
                return HTMLResponse("Zu groß.", 413)
        r = await call_next(request)
        r.headers.setdefault("Content-Security-Policy", CSP)
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "no-referrer"
        r.headers["X-Frame-Options"] = "DENY"
        r.headers.setdefault("Cache-Control", "public, max-age=86400" if request.url.path.startswith("/static/") else "no-store")
        return r

    return app


