"""What suits me: taste, titles without a date, notices about German audio, watched sites, weekly digest, quiet time."""

from __future__ import annotations

from typing import Any, Awaitable

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from ..ai.tooltypes import mute
from ..core.overview import parse
from ..core.profiles import DAY_NAMES, GENRE_NAMES, render
from ..core.state import utcnow
from ..sources.arr import ArrError
from .server import Ctx, ctx

router = APIRouter(prefix="/ich/vorlieben")

QUIET = {"60": "1 Stunde", "480": "8 Stunden", "1440": "1 Tag", "10080": "1 Woche"}


@router.get("")
async def page(c: Ctx = Depends(ctx)) -> Response:
    db = c.hub.profile_db
    p = db.prefs(c.uid)
    until = parse((c.hub.store.state.muted.get(str(c.uid)) or {}).get("until"))
    text = render(db.profile(c.uid), "").replace("<b>Profil </b>", "<b>Das weiß ich über deinen Geschmack</b>").split("<i>Ändern einfach")[0]
    return c.page("vorlieben.html", "ich", "Was zu mir passt", p=p, genres=GENRE_NAMES, days=DAY_NAMES, text=text, watches=db.watches(c.uid),
                  later=c.hub.wishes.wishes(c.uid), sites=c.hub.sites.sites(c.uid), may_sites=c.tools.may(c.uid, "watch_site"), quiet=QUIET,
                  until=until if until and until > utcnow() else None, tz=c.hub.tz)


@router.post("")
async def save(c: Ctx = Depends(ctx)) -> Response:
    f = await c.form()
    p = c.hub.profile_db.prefs(c.uid)
    p.avoid = [g for g in GENRE_NAMES if g in f.getlist("nie")]
    p.like = [g for g in GENRE_NAMES if g in f.getlist("mag") and g not in p.avoid]
    year, stars, day = str(f.get("jahr") or ""), str(f.get("sterne") or "").replace(",", "."), str(f.get("tag") or "")
    try:
        p.from_year, p.min_rating = int(year) if year else None, float(stars) if stars else None
    except ValueError:
        raise ArrError("Jahr und Bewertung müssen Zahlen sein.") from None
    if (p.from_year and not 1900 <= p.from_year <= 2100) or (p.min_rating is not None and not 0 <= p.min_rating <= 10):
        raise ArrError("Das Jahr oder die Bewertung passt nicht (Bewertung: 0 bis 10).")
    p.min_rating = p.min_rating or None
    p.notes = [n for n in p.notes if n in f.getlist("notiz")]
    if note := " ".join(str(f.get("neu") or "").split())[:100]:
        p.notes = [*[n for n in p.notes if n != note], note][-10:]
    p.digest_day = int(day) if day.isdigit() and int(day) < 7 else None
    c.hub.profile_db.save_prefs(c.uid, p)
    return c.go("/ich/vorlieben")


@router.post("/vergessen")
async def forget(c: Ctx = Depends(ctx)) -> Response:
    c.hub.profile_db.forget_all(c.uid)
    return c.go("/ich/vorlieben")


@router.post("/weg")
async def drop(c: Ctx = Depends(ctx)) -> Response:
    """One entry of a list; only one's own."""
    what, _, num = str((await c.form()).get("was") or "").partition(":")
    if not num.isdigit():
        raise ArrError("Das gibt es nicht mehr.")
    n, db = int(num), c.hub.profile_db
    if what == "deutsch" and any(w["id"] == n for w in db.watches(c.uid)):
        db.drop_watch(n)
    elif what == "spaeter":
        c.hub.wishes.remove(n, c.uid)
    elif what == "seite":
        c.hub.sites.remove(n, c.uid)
    return c.go("/ich/vorlieben")


async def said(c: Ctx, work: Awaitable[Any]) -> Response:
    out = await work
    return c.note(getattr(out, "text", "") or "Gespeichert.")


@router.post("/seite")
async def site(c: Ctx = Depends(ctx)) -> Response:
    if not c.tools.may(c.uid, "watch_site"):
        raise ArrError("Das darf nur, wem der Admin es erlaubt hat.")
    f = await c.form()
    kind = str(f.get("art") or "all")
    await c.tools._t_watch_site(c.uid, "add", str(f.get("url") or "").strip()[:500], kind if kind in ("movie", "series") else "all")
    return c.go("/ich/vorlieben")


@router.post("/ruhe")
async def quiet(c: Ctx = Depends(ctx)) -> Response:
    minutes = str((await c.form()).get("minuten") or "")
    mute(c.hub.store, c.uid, int(minutes) if minutes in QUIET else None)
    return c.go("/ich/vorlieben")
