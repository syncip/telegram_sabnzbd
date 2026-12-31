"""Pages for the admin: users with their limits, settings, connection tests, "say what should be"."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from ..config import DEFAULT_MODELS, WEB_ADMIN, load_config, parse_plan
from ..core.accounts import LoginError
from ..core.settings import FIELDS, GROUPS
from ..core.users import AI_KEYS, BLOCKED, LIMIT_KEYS, PENDING, PERMS, USER, limit_text
from ..sources.arr import ArrError
from . import front, probe
from .account import quota
from .server import Ctx, admin

log = logging.getLogger(__name__)
router = APIRouter()

FORM_LIMITS = (("filme_woche", "Filme pro Woche"), ("staffeln_monat", "Staffeln pro Monat"), ("buecher_monat", "Bücher pro Monat"),
               ("tag", "KI-Anfragen pro Tag"))
FORM_PERMS = (("delete_own", "Eigene Titel löschen"), ("delete", "Alle Titel löschen"), ("pause", "Suche der eigenen Titel pausieren"),
              ("repair", "Falsche Sprache reparieren"), ("media", "Mediathek aufräumen"), ("no_limits", "Ohne jedes Limit"))
QUALITIES = ((0, "wie Standard"), (720, "bis 720p"), (1080, "bis 1080p"), (2160, "bis 4K"))


# ---- users --------------------------------------------------------------------------------------------------------
@router.get("/nutzer")
async def users(c: Ctx = Depends(admin)) -> Response:
    logins = c.site.accounts.all()
    rows = []
    for u in c.users.listing():
        if u.role == PENDING:
            continue
        web, phone = u.id in logins, u.id < WEB_ADMIN
        rows.append({"u": u, "where": "Telegram und Webseite" if web and phone else "nur Webseite" if web else "nur Telegram" if phone else "noch nicht angemeldet",
                     "quota": [q for q in quota(c, u.id) if q["key"] not in AI_KEYS], "cap": c.tools.max_quality(u.id),
                     "ai": int(u.usage.value("tag")), "ai_max": c.users.limits_for(u.id).get("tag"), "plex": c.hub.plex_store.get(u.id) is not None})
    return c.page("nutzer.html", "nutzer", "Nutzer", rows=rows, pending=[u for u in c.users.listing() if u.role == PENDING],
                  standard=[limit_text(k, v) for k, v in c.users.defaults.items()], std_quality=c.users.default_quality, has_ai=c.hub.has_ai)


def target(c: Ctx, uid: str) -> int:
    if not uid.isdigit() or int(uid) not in c.users.users:
        raise HTTPException(404, "Diesen Nutzer gibt es nicht.")
    return int(uid)


@router.get("/nutzer/{uid}")
async def user(uid: str, c: Ctx = Depends(admin)) -> Response:
    if uid == "standard":
        own = c.users.defaults
        return c.html("nutzer_karte.html", uid=uid, u=None, own=own, limits=FORM_LIMITS, perms=(), qualities=((0, "ohne Grenze"), *QUALITIES[1:]),
                      quality=c.users.default_quality, others=others(own), login="", standard={}, holds=False, web_only=False)
    i = target(c, uid)
    u = c.users.users[i]
    return c.html("nutzer_karte.html", uid=uid, u=u, own=u.limits, limits=FORM_LIMITS, perms=FORM_PERMS, qualities=QUALITIES, quality=u.quality,
                  others=others(u.limits), login=c.site.accounts.login_of(i) or "", standard=c.users.defaults,
                  holds=any(r.user_id == i and r.kind == "all" and not r.genres and not r.min_gb for r in c.hub.approvals.rules()),
                  web_only=i > WEB_ADMIN)


def others(own: dict) -> list[tuple[str, str]]:
    """Limits set elsewhere (Telegram, "10 Folgen pro Tag"): shown with a way to remove them."""
    form = {k for k, _ in FORM_LIMITS}
    return [(k, limit_text(k, v)) for k, v in own.items() if k not in form and k in LIMIT_KEYS and v is not None]


@router.post("/nutzer/{uid}")
async def save_user(uid: str, c: Ctx = Depends(admin)) -> Response:
    f = await c.form()
    std = uid == "standard"
    i: Any = "standard" if std else target(c, uid)
    values: dict[str, float | None] = {}
    for key, label in FORM_LIMITS:
        raw = str(f.get(key) or "").strip().replace(",", ".")
        try:
            values[key] = float(raw) if raw else None
        except ValueError:
            raise ArrError(f"{label}: „{raw}“ ist keine Zahl.") from None
        if values[key] is not None and not 0 <= values[key] < 1e6:
            raise ArrError(f"{label}: Das geht nicht.")
    for key in f.getlist("weg"):
        if key in LIMIT_KEYS:
            values[str(key)] = None
    q = str(f.get("qualitaet") or "0")
    quality = int(q) if q in ("0", "720", "1080", "2160") else 0
    for key, v in values.items():
        c.users.set_limit(i, key, v)
    if std:
        c.users.default_quality = quality
        c.users.save()
        return c.go("/nutzer")
    u = c.users.users[i]
    if u.role != "admin":
        u.quality = quality
        u.perms = [p for p in PERMS if (p in f if p in dict(FORM_PERMS) else p in u.perms)]
        hold = [r for r in c.hub.approvals.rules() if r.user_id == i and r.kind == "all" and not r.genres and not r.min_gb]
        if "freigabe" in f and not hold:
            c.hub.approvals.add(i, "all")
        elif "freigabe" not in f:
            for r in hold:
                c.hub.approvals.remove(r.id)
    name = " ".join(str(f.get("name") or "").split())[:40]
    if len(name) >= 2 and not any(o.name.lower() == name.lower() and o.id != i for o in c.users.users.values()):
        u.name = name
    c.users.save()
    tg = str(f.get("telegram") or "").strip()
    if tg and i > WEB_ADMIN:
        if not tg.isdigit() or not 1000 < int(tg) < WEB_ADMIN:
            raise ArrError("Die Telegram-ID ist eine Zahl. @userinfobot verrät sie.")
        if c.users.is_allowed(int(tg)):
            raise ArrError(f"Diese Telegram-ID gehört schon {c.users.name(int(tg))}.")
        c.site.moves.append((i, int(tg)))
        c.site.restart()
    return c.go("/nutzer")


@router.post("/nutzer")
async def new_user(c: Ctx = Depends(admin)) -> Response:
    """A user for the web page; the link lets them choose name and password."""
    try:
        uid = c.site.accounts.add_user(str((await c.form()).get("name") or ""))
    except LoginError as e:
        return c.note(str(e), False)
    return link(c, uid)


def link(c: Ctx, uid: int) -> Response:
    base = c.hub.cfg.web_url or str(c.request.base_url).rstrip("/")
    return c.html("nutzer_link.html", url=f"{base}/einladung/{c.site.accounts.invite(uid)}", name=c.users.name(uid))


@router.post("/nutzer/{uid}/einladen")
async def invite(uid: str, c: Ctx = Depends(admin)) -> Response:
    """Also the way out of a forgotten password."""
    i = target(c, uid)
    if not c.users.is_allowed(i):
        raise ArrError("Erst freigeben, dann einladen.")
    return link(c, i)


@router.post("/nutzer/{uid}/rolle")
async def role(uid: str, c: Ctx = Depends(admin)) -> Response:
    i, what = target(c, uid), str((await c.form()).get("was") or "")
    if i == c.uid:
        raise ArrError("Dich selbst kannst du nicht sperren oder entfernen.")
    try:
        if what == "weg":
            c.users.remove(i)
        elif what in ("ok", "sperren"):
            pending = c.users.role(i) == PENDING
            c.users.set_role(i, USER if what == "ok" else BLOCKED)
            if what == "ok" and pending:
                await c.hub.notify_user(i, "Dein Zugang ist freigegeben. Schreib mir einfach, was du sehen möchtest.")
    except ValueError as e:
        raise ArrError(str(e)) from None
    return c.go("/nutzer")


# ---- "just say it" --------------------------------------------------------------------------------------------------------
@router.post("/sagen")
async def say(c: Ctx = Depends(admin)) -> Response:
    """One sentence for the AI with the admin tools ("Lena darf 3 Filme pro Woche", "neues Profil 4K nur Englisch").
    What needs a yes comes back with buttons."""
    text = " ".join(str((await c.form()).get("text") or "").split())[:500]
    if len(text) < 4:
        raise ArrError("Schreib in einem Satz, was gelten soll.")
    c.tools.take_outbox(c.uid)
    a = await c.hub.ask(c.uid, c.uid, text)
    web = front.WebFront(c.hub, c.hub.accounts)
    last = c.hub.db.messages(c.uid, 1)
    before = last[0]["id"] if last else 0
    await web.outbox(c.uid, c.tools.take_outbox(c.uid))
    boxes = [m for m in reversed(c.hub.db.messages(c.uid, 10)) if m["id"] > before]
    c.hub.db.run("UPDATE messages SET read=1 WHERE uid=? AND id>?", (c.uid, before))
    c.view.forget()
    return c.html("gesagt.html", text=a.text or "", boxes=boxes)


# ---- settings -----------------------------------------------------------------------------------------------------------------
@router.get("/einstellungen")
async def settings(c: Ctx = Depends(admin), neu: str = "") -> Response:
    lists: dict[str, list[str]] = {}
    for prefix, svc in (("RADARR", c.hub.radarr), ("SONARR", c.hub.sonarr)):
        if svc is None:
            continue
        try:
            lists[f"{prefix}_QUALITY_PROFILE"] = [p["name"] for p in await svc.quality_profiles()]
            lists[f"{prefix}_ROOT_FOLDER"] = [r["path"] for r in await svc.root_folders()]
        except ArrError as e:
            log.info("Einstellungen: %s", e)
    profiles = []
    for kind, svc in (("Filme", c.hub.radarr), ("Serien", c.hub.sonarr)):
        try:
            for p in await svc.quality_profiles() if svc else []:
                profiles.append({"name": p["name"], "for": kind, "res": c.view.max_res(p), "sound": front_sound(p)})
        except ArrError:
            pass
    return c.page("einstellungen.html", "einstellungen", "Einstellungen", groups=GROUPS, settings=c.site.settings, lists=lists, profiles=profiles,
                  problems=c.hub.cfg.gaps + c.hub.cfg.problems, telegram_error=c.site.telegram_error, neu=neu == "1", has_ai=c.hub.has_ai,
                  models=DEFAULT_MODELS)


def front_sound(p: dict) -> str:
    from ..core.profilepick import ANY, SOUNDS, sound_of

    s = sound_of(p)
    return "nicht festgelegt" if s == ANY else SOUNDS[s]


async def form_values(c: Ctx, group: Any) -> dict[str, str]:
    """What was typed; an empty key field means "leave it as it is"."""
    f, out = await c.form(), {}
    for x in group.fields:
        raw = str(f.get(x.name) or "").strip()[:2000]
        if "\n" in raw or "\r" in raw:
            raise ArrError(f"{x.label}: Zeilenumbrüche gehen nicht.")
        if x.kind == "key":
            if f"weg_{x.name}" in f:
                out[x.name] = ""
            elif raw:
                out[x.name] = raw
        elif x.kind == "check":
            out[x.name] = "1" if x.name in f else "0"
        elif x.kind == "url":
            if raw and not raw.startswith(("http://", "https://")):
                raw = "http://" + raw
            out[x.name] = raw.rstrip("/")
        elif x.kind == "number":
            if raw and not raw.isdigit():
                raise ArrError(f"{x.label}: Bitte eine ganze Zahl eintragen.")
            out[x.name] = raw
        elif x.kind == "select":
            if raw in dict(x.options):
                out[x.name] = raw
        else:
            out[x.name] = raw
    # an untouched default is not a setting of its own
    return {k: v for k, v in out.items() if not (v == FIELDS[k].default and not c.site.settings.has(k))}


def group_of(key: str) -> Any:
    g = next((g for g in GROUPS if g.key == key), None)
    if g is None:
        raise HTTPException(404, "Diese Einstellung gibt es nicht.")
    return g


@router.post("/einstellungen/{key}")
async def save(key: str, c: Ctx = Depends(admin)) -> Response:
    values = await form_values(c, group_of(key))
    try:
        parse_plan(values.get("SEARCH_PLAN"))
    except ValueError as e:
        raise ArrError(str(e)) from None
    before = set(load_config(c.site.settings.merged(), lenient=True).problems)
    new = [p for p in load_config({**c.site.settings.merged(), **values}, lenient=True).problems if p not in before]
    if new:
        raise ArrError(new[0])
    if not c.site.settings.save(values):
        return c.note("Es hat sich nichts geändert.")
    log.info("Einstellungen gespeichert: %s", key)
    c.site.restart()
    return c.html("gespeichert.html")


@router.post("/einstellungen/{key}/test")
async def test(key: str, c: Ctx = Depends(admin)) -> Response:
    g = group_of(key)
    if not g.test:
        raise HTTPException(404, "Hier gibt es nichts zu testen.")
    ok, text = await probe.probe(g.test, {**c.site.settings.merged(), **await form_values(c, g)})
    return c.html("test.html", ok=ok, text=text)
