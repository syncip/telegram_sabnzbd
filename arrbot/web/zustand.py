"""Condition page (what is wrong, repair, links) and the reports: usage, month, activity, rules, version."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from ..ai import recipes
from ..ai.agent import PRICES
from ..core import activity, condition, debuglog, limitadvice, monthly, stats, watchask
from ..core.profiles import GENRE_NAMES
from ..sources.arr import ArrError
from . import front, links
from .server import Ctx, admin

router = APIRouter(prefix="/zustand")

TABS = (("", "Zustand"), ("verbrauch", "Verbrauch"), ("monat", "Monatsbericht"), ("aktivitaet", "Aktivität"), ("regeln", "Freigaben und Nachfragen"),
        ("protokoll", "Protokoll"), ("version", "Version"))
MODES = {"all": "Alles", "problems": "Nur Probleme", "users": "Nach Nutzern"}
DAYS = {"1": "Heute", "7": "7 Tage", "30": "30 Tage"}
KINDS = {"all": "Filme und Serien", "movie": "Filme", "series": "Serien"}


async def data(c: Ctx) -> dict:
    now = c.hub.condition
    st: condition.State | None = await now.get()
    # without the wishes and services themselves: their addresses depend on how this page was opened
    points = [(p, [(label, url) for label, raw in p.links if (url := links.resolve(c, raw))]) for p in st.points] if st else []
    return {"st": st, "points": points, "sucht": now.running, "fehler": now.error, "at": c.view.ago(now.at.isoformat()) if now.at else "",
            "healed": [(c.view.ago(at), text) for at, text in c.hub.db.get("zustand:behoben", [])[:8]],
            "apps": [(label, url) for app, label in links.NAMES.items() if (url := links.base(c, app))],
            "tabs": TABS, "tab": "", "has_ai": c.hub.has_ai}


@router.get("")
async def page(c: Ctx = Depends(admin)) -> Response:
    return c.page("zustand.html", "zustand", "Zustand", **await data(c))


@router.get("/teil")
async def part(c: Ctx = Depends(admin)) -> Response:
    return c.html("zustand_teil.html", **await data(c))


@router.post("/pruefen")
async def check(c: Ctx = Depends(admin)) -> Response:
    c.hub.condition.start()
    return await part(c)


@router.post("/beheben")
async def fix(c: Ctx = Depends(admin)) -> Response:
    """One point, or everything that can be repaired. Only what is on the list right now."""
    what = str((await c.form()).get("was") or "")
    st: condition.State | None = c.hub.condition.value
    todo = [p for p in st.fixes if what in ("alles", p.fix[1])] if st else []  # type: ignore[index]
    if not todo:
        raise ArrError("Das gibt es nicht mehr. Bitte neu prüfen.")
    done, failed = [], []
    for p in todo:
        try:
            done.append(front.plain(await condition.repair(c.hub, c.uid, p.fix[1])))  # type: ignore[index]
        except ArrError as e:
            failed.append(f"{p.title}: {e}")
    c.view.forget()
    c.hub.condition.forget()
    text = done[0] if len(done) == 1 and not failed else f"{len(done)} von {len(todo)} erledigt." if len(todo) > 1 else ""
    return c.note(" ".join(x for x in (text, *failed[:3]) if x), not failed, refresh="neu")


@router.post("/stumm")
async def mute(c: Ctx = Depends(admin)) -> Response:
    key = str((await c.form()).get("was") or "")
    st: condition.State | None = c.hub.condition.value
    if not st or not any(p.mute and p.mute == key for p in st.points):
        raise ArrError("Das gibt es nicht mehr. Bitte neu prüfen.")
    c.hub.arr_watch.mute(*key.split("|", 1))
    st.points = [p for p in st.points if p.mute != key]
    return c.note("Das melde ich nicht mehr, bis es einmal weg war.", refresh="neu")


# ---- reports: the same texts as in the bot -----------------------------------------------------------------------------------
def report(c: Ctx, tab: str, title: str, text: str, **more: Any) -> Response:
    return c.page("bericht.html", "zustand", title, tabs=TABS, tab=tab, text=text, **{"seg": [], "form": "", **more})


@router.get("/verbrauch")
async def usage(c: Ctx = Depends(admin)) -> Response:
    u, model = c.hub.agent.usage, c.hub.cfg.llm.model
    advice = limitadvice.advise(c.users)
    own = c.tools.recipes.all() if c.tools.recipes else []
    return report(c, "verbrauch", "Verbrauch", stats.render(c.users, c.hub.store, model, c.hub.tz, price_known=model in PRICES, cache=(u.total_cached, u.total_input)),
                  form="limits", advice=limitadvice.render(advice, c.users), can=bool(advice.total), recipes=own, recipes_text=recipes.render_list(own))


@router.post("/limits")
async def limits(c: Ctx = Depends(admin)) -> Response:
    which = str((await c.form()).get("was") or "")
    if which not in ("all", "total", "standard"):
        raise HTTPException(400, "Diese Angabe passt nicht.")
    return c.note(limitadvice.apply(limitadvice.advise(c.users), c.users, which))


@router.post("/werkzeug")
async def drop_recipe(c: Ctx = Depends(admin)) -> Response:
    name = str((await c.form()).get("name") or "")
    if not c.tools.recipes or not c.tools.recipes.remove(name):
        raise ArrError("Dieses Werkzeug gibt es nicht mehr.")
    return c.go("/zustand/verbrauch")


@router.get("/monat")
async def month(c: Ctx = Depends(admin), welcher: str = "") -> Response:
    today = datetime.now(c.hub.tz).date()
    before = monthly.previous_month(today)
    this = today.strftime("%Y-%m")
    chosen = this if welcher == this else before
    return report(c, "monat", "Monatsbericht", c.hub.monthly_text(chosen), seg=[(f"/zustand/monat?welcher={m}", monthly.month_label(m), m == chosen) for m in (before, this)])


@router.get("/aktivitaet")
async def what_happened(c: Ctx = Depends(admin), art: str = "all", tage: str = "7", wer: str = "") -> Response:
    art, tage = art if art in MODES else "all", tage if tage in DAYS else "7"
    who = int(wer) if wer.isdigit() and int(wer) in c.users.users else None
    text = activity.render(c.hub.activity_db.entries(int(tage), who), int(tage), c.hub.tz, c.users.name, art, c.users.name(who) if who else None)
    w = f"&wer={who}" if who else ""
    seg = [(f"/zustand/aktivitaet?art={k}&tage={tage}{w}", v, k == art) for k, v in MODES.items()]
    seg += [(f"/zustand/aktivitaet?art={art}&tage={k}{w}", v, k == tage) for k, v in DAYS.items()]
    return report(c, "aktivitaet", "Aktivität", text, seg=seg, form="wer", people=c.users.listing(), who=who, art=art, tage=tage)


@router.get("/protokoll")
async def protocol(c: Ctx = Depends(admin)) -> Response:
    """The last requests of the admin with every step, to see why something went the way it did."""
    return report(c, "protokoll", "Protokoll", debuglog.LOG.render(c.uid, c.hub.tz, 10, limit=20000))


@router.get("/version")
async def about(c: Ctx = Depends(admin)) -> Response:
    return report(c, "version", "Version", await c.hub.bot_info(c.uid))


# ---- wishes that need a yes, questions about what was watched -------------------------------------------------------------------
@router.get("/regeln")
async def rules(c: Ctx = Depends(admin)) -> Response:
    a = c.hub.approvals
    return c.page("freigaben.html", "zustand", "Freigaben und Nachfragen", tabs=TABS, tab="regeln", rules=[(r, r.text(c.users.name)) for r in a.rules()],
                  pending=[(p, c.users.name(p.user_id)) for p in a.pending()], people=[u for u in c.users.listing() if u.role == "user"], kinds=KINDS,
                  genres=GENRE_NAMES, ask=watchask.load(c.hub.rules), has_plex=bool(c.hub.servers.names))


@router.post("/regeln")
async def add_rule(c: Ctx = Depends(admin)) -> Response:
    f = await c.form()
    who, kind, genre = str(f.get("wer") or ""), str(f.get("art") or "all"), str(f.get("genre") or "")
    gb = str(f.get("gb") or "").replace(",", ".")
    try:
        size = float(gb) if gb else None
    except ValueError:
        size = -1.0
    if kind not in KINDS or (who and not (who.isdigit() and int(who) in c.users.users)) or (genre and genre not in GENRE_NAMES) or (size is not None and not 0 < size < 10000):
        raise ArrError("Diese Angabe passt nicht.")
    c.hub.approvals.add(int(who) if who else None, kind, [genre] if genre else None, size)
    return c.go("/zustand/regeln")


@router.post("/regeln/{rid}/weg")
async def drop_rule(rid: int, c: Ctx = Depends(admin)) -> Response:
    c.hub.approvals.remove(rid)
    return c.go("/zustand/regeln")


@router.post("/freigabe/{pid}")
async def decide(pid: str, c: Ctx = Depends(admin)) -> Response:
    _, text = await c.tools.decide(pid, (await c.form()).get("ja") == "1")
    c.view.forget()
    return c.note(text)


@router.post("/nachfragen")
async def questions(c: Ctx = Depends(admin)) -> Response:
    f = await c.form()
    s = watchask.load(c.hub.rules)
    s.on = "an" in f
    for key, name, most in (("every", "tage", 365), ("max", "hoechstens", 20), ("after", "nach", 365)):
        raw = str(f.get(name) or "")
        if not raw.isdigit() or not 1 <= int(raw) <= most:
            raise ArrError(f"Bitte Zahlen von 1 bis {most} eintragen.")
        setattr(s, key, int(raw))
    watchask.save(c.hub.rules, s)
    return c.note("Gespeichert.")
