"""Login, first set-up, invitations, own profile (Plex, password, notices) and messages."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException

from ..config import WEB_ADMIN
from ..core import notify
from ..core.accounts import SESSION_DAYS, LoginError
from ..core.settings import GROUPS
from ..core.state import utcnow
from ..core.users import AI_KEYS, TITLE_KEYS, limit_text
from ..sources import plex
from . import front
from .server import COOKIE, Busy, Ctx, ctx

log = logging.getLogger(__name__)
router = APIRouter()

START = ("radarr", "sonarr", "sab", "ki", "tmdb", "medien", "telegram")  # steps of the first set-up


def secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"


def with_session(request: Request, r: Response, token: str) -> Response:
    r.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure(request), path="/")
    return r


def site_of(request: Request) -> Any:
    s = request.app.state.site
    if s.hub is None:
        raise Busy
    return s


def inside(url: str) -> str:
    """Only a path of this page, never another website."""
    return url if url.startswith("/") and not url.startswith("//") and "\\" not in url and ":" not in url else "/"


# ---- login ----------------------------------------------------------------------------------------------------
@router.get("/anmelden")
async def login_page(request: Request, weiter: str = "/") -> Response:
    site = site_of(request)
    if not site.accounts.any():
        return RedirectResponse("/einrichten", 303)
    if site.accounts.session(request.cookies.get(COOKIE)):
        return RedirectResponse(inside(weiter), 303)
    return request.app.state.render("anmelden.html", weiter=inside(weiter), error="", login="")


@router.post("/anmelden")
async def login(request: Request) -> Response:
    site, form = site_of(request), await request.form()
    name, weiter = str(form.get("login") or ""), inside(str(form.get("weiter") or "/"))
    try:
        token = site.accounts.log_in(name, str(form.get("password") or ""), request.client.host if request.client else "?")
    except LoginError as e:
        return request.app.state.render("anmelden.html", 401, weiter=weiter, error=str(e), login=name[:60])
    return with_session(request, RedirectResponse(weiter, 303), token)


@router.post("/abmelden")
async def logout(c: Ctx = Depends(ctx)) -> Response:
    c.site.accounts.end(c.request.cookies.get(COOKIE) or "")
    r = RedirectResponse("/anmelden", 303)
    r.delete_cookie(COOKIE, path="/")
    return r


# ---- first start: whoever opens the page first creates the admin account ------------------------------------------
@router.get("/einrichten")
async def setup_page(request: Request) -> Response:
    site = site_of(request)
    if site.accounts.any():
        return RedirectResponse("/", 303)
    return request.app.state.render("einrichten.html", error="", login="", groups=[g for g in GROUPS if g.key in START],
                                    settings=site.settings, adopted=adopted(site))


def adopted(site: Any) -> list[str]:
    """Names of the services that docker-compose.yml already knows."""
    return [g.title for g in GROUPS if g.key in START and any(site.settings.from_env(f.name) for f in g.fields if f.kind in ("key", "url"))]


@router.post("/einrichten")
async def setup(request: Request) -> Response:
    site, form = site_of(request), await request.form()
    if site.accounts.any():
        return RedirectResponse("/", 303)
    hub, name = site.hub, str(form.get("login") or "")
    uid = hub.cfg.admin_id
    try:
        if str(form.get("password") or "") != str(form.get("again") or ""):
            raise LoginError("Die beiden Kennwörter sind nicht gleich.")
        site.accounts.set_login(uid, name, str(form.get("password") or ""))
    except LoginError as e:
        return request.app.state.render("einrichten.html", 400, error=str(e), login=name[:60], settings=site.settings,
                                        groups=[g for g in GROUPS if g.key in START], adopted=adopted(site))
    if hub.users.name(uid) == str(uid):
        hub.users.touch_name(uid, " ".join(name.split())[:40])
    log.info("Webseite: Admin-Konto angelegt")
    for f in hub.fronts:
        if f.name == "telegram" and f.reaches(uid):
            await f.send(uid, "Für die Webseite der Medienzentrale wurde gerade dein Admin-Konto angelegt. "
                              "Warst du das nicht? Dann beende den Container und lösche data/zentrale.db.", None, "plain")
    token = site.accounts.start(uid)
    return with_session(request, RedirectResponse("/einstellungen/radarr?neu=1", 303), token)


# ---- invitation ---------------------------------------------------------------------------------------------------
@router.get("/einladung/{token}")
async def invitation(request: Request, token: str) -> Response:
    site = site_of(request)
    uid = site.accounts.invited(token)
    if uid is None:
        raise HTTPException(404, "Dieser Link ist abgelaufen. Der Admin kann dir einen neuen geben.")
    return request.app.state.render("einladung.html", token=token, error="", login=site.accounts.login_of(uid) or site.hub.users.name(uid),
                                    name=site.hub.users.name(uid))


@router.post("/einladung/{token}")
async def accept(request: Request, token: str) -> Response:
    site, form = site_of(request), await request.form()
    name = str(form.get("login") or "")
    try:
        if str(form.get("password") or "") != str(form.get("again") or ""):
            raise LoginError("Die beiden Kennwörter sind nicht gleich.")
        uid = site.accounts.accept(token, name, str(form.get("password") or ""))
    except LoginError as e:
        return request.app.state.render("einladung.html", 400, token=token, error=str(e), login=name[:60], name="")
    return with_session(request, RedirectResponse("/", 303), site.accounts.start(uid))


# ---- messages --------------------------------------------------------------------------------------------------------
@router.get("/meldungen")
async def messages(c: Ctx = Depends(ctx)) -> Response:
    items = c.hub.db.messages(c.uid)
    r = c.page("meldungen.html", "meldungen", "Meldungen", items=items)
    c.hub.db.run("UPDATE messages SET read=1 WHERE uid=?", (c.uid,))
    return r


@router.post("/meldungen/{mid}")
async def press(mid: int, c: Ctx = Depends(ctx)) -> Response:
    """A button of a message. Only what is written in the stored message can be pressed."""
    m, data = c.hub.db.message_of(c.uid, mid), str((await c.form()).get("data") or "")
    if m is None:
        raise HTTPException(404, "Diese Meldung gibt es nicht mehr.")
    if m["done"] or not any(data == d for row in m["rows"] for _, d in row):
        raise HTTPException(409, "Diese Auswahl ist schon erledigt.")
    c.hub.db.run("UPDATE messages SET done=1 WHERE id=?", (mid,))  # first: a double click must not act twice
    text, rows = await front.press_safe(c.hub, c.uid, data)
    c.view.forget()
    if text or rows:
        label = next(lb for row in m["rows"] for lb, d in row if d == data)
        c.hub.db.run("UPDATE messages SET text=?, rows=?, done=?, style='plain' WHERE id=?",
                     (text if rows else f"{front.plain(label)}: {front.plain(text)}", _json(rows), 0 if rows else 1, mid))
    return c.html("meldung.html", m=c.hub.db.message_of(c.uid, mid))


def _json(rows: Any) -> str | None:
    import json

    return json.dumps(rows) if rows else None


@router.get("/meldungen/{mid}/datei/{i}")
async def message_file(mid: int, i: int, c: Ctx = Depends(ctx)) -> Response:
    m = c.hub.db.message_of(c.uid, mid)
    if m is None or not 0 <= i < len(m["files"]):
        raise HTTPException(404, "Diese Datei gibt es nicht mehr.")
    path, name = m["files"][i]
    import os

    if not os.path.isfile(path):
        raise HTTPException(404, "Diese Datei gibt es nicht mehr. Wünsch dir das Buch noch einmal.")
    return FileResponse(path, filename=name, media_type="application/octet-stream")


# ---- own profile -------------------------------------------------------------------------------------------------------
def quota(c: Ctx, uid: int) -> list[dict]:
    """Every limit of a user with what is used: for the bars."""
    from datetime import datetime, timedelta, timezone

    from ..core.users import PERIODS, TITLE_WHAT

    u, out = c.users.users[uid], []
    if u.role == "admin" or "no_limits" in u.perms:
        return []
    for key, limit in sorted(c.users.limits_for(uid).items(), key=lambda kv: (kv[0] in AI_KEYS, kv[0])):
        if key in TITLE_KEYS:
            what, period = key.split("_")
            since = datetime.now(timezone.utc) - timedelta(seconds=PERIODS[period][1])
            used: float = sum(int(a.get(what) or 0) for a in u.adds if datetime.fromisoformat(a["at"]) > since)
            label = f"{TITLE_WHAT[what]} pro {PERIODS[period][0]}"
        elif key in AI_KEYS:
            used, label = u.usage.value(key), "KI-" + AI_KEYS[key]
        else:
            continue
        out.append({"key": key, "label": label, "used": used, "limit": limit, "full": used >= limit,
                    "pct": min(100, int(100 * used / limit)) if limit else 100, "text": limit_text(key, limit)})
    return out


@router.get("/ich")
async def me(c: Ctx = Depends(ctx)) -> Response:
    return c.page("ich.html", "ich", "Mein Konto", **me_data(c))


def me_data(c: Ctx) -> dict:
    return {"plex": c.hub.plex_store.get(c.uid), "jelly": c.hub.servers.jelly_of(c.uid), "has_jelly": c.hub.jelly is not None, "login": c.site.accounts.login_of(c.uid), "quota": quota(c, c.uid),
            "kinds": NOTICES, "wants": notify.prefs(c.hub.store, c.uid),
            "cap": c.tools.max_quality(c.uid), "has_plex": True, "has_telegram": c.hub.telegram is not None, "user": c.users.users[c.uid],
            "new_off": c.hub.plex_store.get_meta(f"new_off:{c.uid}") == "1"}


NOTICES = {"start": "Ein Download beginnt", "done": "Etwas ist fertig", "problem": "Etwas klappt nicht", "nothing": "Nichts gefunden, es wird weitergesucht"}


@router.post("/ich/meldungen")
async def me_notices(c: Ctx = Depends(ctx)) -> Response:
    form = await c.form()
    notify.change(c.hub.store, c.uid, **{k: k in form for k in NOTICES})
    c.hub.plex_store.set_meta(f"new_off:{c.uid}", None if "neu" in form else "1")
    return c.note("Gespeichert.")


@router.post("/ich/kennwort")
async def me_password(c: Ctx = Depends(ctx)) -> Response:
    form = await c.form()
    if not c.site.accounts.verify(c.uid, str(form.get("old") or "")):
        return c.note("Das jetzige Kennwort stimmt nicht.", False)
    if form.get("password") != form.get("again"):
        return c.note("Die beiden neuen Kennwörter sind nicht gleich.", False)
    try:
        c.site.accounts.set_login(c.uid, str(form.get("login") or ""), str(form.get("password") or ""))
    except LoginError as e:
        return c.note(str(e), False)
    return with_session(c.request, c.go("/ich"), c.site.accounts.start(c.uid))  # the other devices are logged out


@router.get("/ich/plex")
async def plex_card(c: Ctx = Depends(ctx)) -> Response:
    return c.html("ich_plex.html", code="", plex=c.hub.plex_store.get(c.uid), error="")


# ---- Telegram: a link to the bot, the bot reports back ------------------------------------------------------------------
@router.get("/ich/telegram")
async def telegram_card(c: Ctx = Depends(ctx), wartet: str = "") -> Response:
    linked = c.uid < WEB_ADMIN
    if wartet and not linked:
        return Response(status_code=204)  # still waiting: the card stays as it is
    return c.html("ich_telegram.html", linked=linked, url="", bot=c.site.bot_name)


@router.post("/ich/telegram")
async def telegram_link(c: Ctx = Depends(ctx)) -> Response:
    if c.uid >= WEB_ADMIN and c.site.bot_name:
        return c.html("ich_telegram.html", linked=False, bot=c.site.bot_name, url=f"https://t.me/{c.site.bot_name}?start={c.site.telegram_code(c.uid)}")
    return await telegram_card(c)


@router.post("/ich/plex")
async def plex_link(c: Ctx = Depends(ctx)) -> Response:
    """Step 1: a code for plex.tv/link. The page then asks every few seconds whether it was entered."""
    pin, code = await c.hub.plex_client.create_pin()
    c.hub.db.set(f"plexpin:{c.uid}", [pin, code, utcnow().isoformat()])
    return c.html("ich_plex.html", code=code, plex=None, error="")


@router.get("/ich/plex/warten")
async def plex_wait(c: Ctx = Depends(ctx)) -> Response:
    pin = c.hub.db.get(f"plexpin:{c.uid}")
    if not pin:
        return c.html("ich_plex.html", code="", plex=c.hub.plex_store.get(c.uid), error="")
    if (utcnow() - utcnow().fromisoformat(pin[2])).total_seconds() > 900:
        c.hub.db.set(f"plexpin:{c.uid}", None)
        return c.html("ich_plex.html", code="", plex=None, error="Der Code ist abgelaufen. Bitte noch einmal verbinden.")
    client = c.hub.plex_client
    try:
        token = await client.check_pin(pin[0])
        if not token:
            return c.html("ich_plex.html", code=pin[1], plex=None, error="")
        c.hub.db.set(f"plexpin:{c.uid}", None)
        known = c.hub.plex_store.get(c.hub.cfg.admin_id) or next(iter(c.hub.plex_store.all()), None)
        url, stoken, machine, name = await client.pick_server(token, known.machine_id if known else None)
        acc = plex.Account(c.uid, token, await client.username(token), url, stoken, machine, name, utcnow().isoformat())
    except plex.PlexError as e:
        return c.html("ich_plex.html", code="", plex=None, error=str(e))
    c.hub.plex_store.save(acc)
    c.hub.run_later(first_sync(c, acc))
    return c.html("ich_plex.html", code="", plex=acc, error="")


@router.post("/ich/jellyfin")
async def jelly_link(c: Ctx = Depends(ctx)) -> Response:
    f = await c.form()
    error = ""
    try:
        if c.hub.jelly is None:
            raise plex.PlexError("Jellyfin ist nicht eingerichtet.")
        ident, name = await c.hub.jelly.login(str(f.get("jname") or "").strip(), str(f.get("jpass") or ""))
        c.hub.servers.link_jelly(c.uid, ident, name)
        c.hub.run_later(first_sync(c, c.hub.servers.jelly_of(c.uid)))
    except plex.PlexError as e:
        error = str(e)
    return c.html("ich_jellyfin.html", jelly=c.hub.servers.jelly_of(c.uid), error=error)


@router.post("/ich/jellyfin/trennen")
async def jelly_unlink(c: Ctx = Depends(ctx)) -> Response:
    c.hub.servers.unlink_jelly(c.uid)
    return c.html("ich_jellyfin.html", jelly=None, error="")


async def first_sync(c: Ctx, acc: Any) -> None:
    try:
        await c.hub.plex_sync(acc)
    except (plex.PlexError, OSError) as e:
        log.info("Plex-Abgleich: %s", e)


@router.post("/ich/plex/trennen")
async def plex_unlink(c: Ctx = Depends(ctx)) -> Response:
    c.hub.plex_store.remove(c.uid)
    return c.html("ich_plex.html", code="", plex=None, error="")


