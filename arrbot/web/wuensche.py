"""Page "Wünsche": many at once (search, delete), and the check whether a wish is still open."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from ..core.overview import Wish
from ..core.wishcheck import DONE, DOUBT, LESS, MORE, OPEN, PART, STATES, Verdict
from ..sources.arr import ArrError
from .pages import may_delete, search_some
from .server import Ctx, admin, ctx

log = logging.getLogger(__name__)
router = APIRouter()
ORDER = [DONE, MORE, LESS, PART, DOUBT, OPEN]
HEADS = {DONE: "Schon da, kann geschlossen werden", MORE: "Gewünschtes ist da, gesucht wird mehr", LESS: "Reicht, besser wird noch gesucht", PART: "Teilweise da", DOUBT: "Nicht sicher",
         OPEN: "Muss offen bleiben"}
ACTIONS = {DONE: "Schließen", MORE: "Nur Gewünschtes behalten", LESS: "So reicht es", PART: "Vorhandenes nicht mehr suchen", DOUBT: "Trotzdem schließen"}


# ---- many at once ------------------------------------------------------------------------------------------------------
async def picked(c: Ctx, f: Any) -> list[Wish]:
    """The ticked wishes, or the one whose button was pressed. Only what is really in the list."""
    ids = {str(f.get("eins"))} if f.get("eins") else {str(x) for x in f.getlist("id")}
    out = [w for w in await c.view.wishes() if w.key in ids and (c.admin or c.uid in w.owners or may_delete(c, w))]
    if not out:
        raise ArrError("Es ist nichts ausgewählt.")
    return out


@router.post("/wuensche/suchen")
async def search(c: Ctx = Depends(ctx)) -> Response:
    return await search_some(c, [w for w in await picked(c, await c.form()) if c.admin or c.uid in w.owners])


@router.post("/wuensche/fragen")
async def ask(c: Ctx = Depends(ctx)) -> Response:
    """The full list before anything is deleted."""
    all_ = await picked(c, await c.form())
    hits = [w for w in all_ if may_delete(c, w)]
    if not hits:
        raise ArrError("Diese Wünsche darfst du nicht löschen.")
    return c.html("wuensche_frage.html", hits=hits, refused=len(all_) - len(hits), effect=lambda w: effect(c, w))


def shared(c: Ctx, w: Wish) -> bool:
    """Somebody else wants it as well: then only the own name goes."""
    return not c.admin and w.kind != "book" and c.uid in w.owners and len(w.owners) > 1


def effect(c: Ctx, w: Wish) -> str:
    if shared(c, w):
        return "andere wünschen sich das auch, nur dein Wunsch wird gelöscht"
    if w.kind == "book":
        return "Chaptarr sucht nicht mehr danach"
    if w.files:
        return "Vorhandenes bleibt, es wird nur nicht weiter gesucht"
    return f"wird aus {'Radarr' if w.kind == 'movie' else 'Sonarr'} entfernt"


@router.post("/wuensche/loeschen")
async def delete(c: Ctx = Depends(ctx)) -> Response:
    done, failed = 0, []
    for w in await picked(c, await c.form()):
        if not may_delete(c, w):
            continue
        try:
            await withdraw(c, w)
            done += 1
        except ArrError as e:
            failed.append(f"{w.title}: {e}")
    c.view.forget()
    log.info("Wünsche gelöscht von %s: %s, nicht: %s", c.uid, done, len(failed))
    return c.note(f"{done} {'Wunsch' if done == 1 else 'Wünsche'} gelöscht." + (" Nicht gelöscht: " + "; ".join(failed[:4]) if failed else ""), not failed,
                  refresh="neu")


async def withdraw(c: Ctx, w: Wish) -> None:
    """Take a wish back. A file that is there is never touched."""
    if w.kind == "book":
        if w.arr_id:
            await c.tools.chaptarr.cancel(w.arr_id)
            await c.tools.chaptarr.unwant(w.arr_id)
        for p in [p for p in c.tools.books.items if w.key == f"buch:{p.at}"]:
            c.tools.books.remove(p)
        return
    item, key, _ = await c.tools._managed(c.uid, w.kind, w.arr_id, delete=True)
    if shared(c, w):
        c.hub.store.step_back(c.uid, w.kind, item.get("tmdbId" if w.kind == "movie" else "tvdbId"), key)
        return
    svc = c.tools._svc(w.kind)
    if item.get("hasFile") or (item.get("statistics") or {}).get("episodeFileCount"):
        await svc.cancel(w.arr_id)
        await svc.set_monitored(w.arr_id, False)
        c.hub.db.event(key, "Wunsch gelöscht, Vorhandenes bleibt")
    else:
        await svc.delete(w.arr_id, delete_files=False)
        c.hub.db.drop_events(key)
    c.hub.store.forget(key)


# ---- still open? ---------------------------------------------------------------------------------------------------------
def data(c: Ctx) -> dict:
    p = c.hub.wishcheck
    rows = sorted((v for v in p.rows() if c.admin or c.uid in v.owners), key=lambda v: c.view.sort_key(v.title))
    kept = [v for v in rows if p.is_kept(v)]
    last = p.last
    return {"groups": [(s, HEADS[s], [v for v in rows if v.state == s and v not in kept]) for s in ORDER], "kept": kept, "total": len(rows),
            "states": STATES, "actions": ACTIONS, "running": p.running or p.stale(), "auto": p.auto, "error": last.get("error"),
            "at": c.view.ago(last["at"]) if last.get("at") else "", "names": lambda v: ", ".join(c.users.name(o) for o in v.owners) if c.admin else ""}


@router.get("/wuensche/pruefung")
async def check_page(c: Ctx = Depends(ctx)) -> Response:
    if c.hub.wishcheck.stale() and not c.hub.wishcheck.running:
        c.hub.run_later(c.hub.wishcheck.run())
    return c.page("pruefung.html", "wuensche", "Wünsche prüfen", **data(c))


@router.get("/teil/pruefung")
async def check_part(c: Ctx = Depends(ctx)) -> Response:
    return c.html("pruefung_teil.html", **data(c))


@router.post("/wuensche/pruefung")
async def check_now(c: Ctx = Depends(ctx)) -> Response:
    if not c.hub.wishcheck.running:
        c.hub.run_later(c.hub.wishcheck.run())
    return c.note("Alle offenen Wünsche werden geprüft. Die Liste erneuert sich von allein.", refresh="neu")


def verdicts(c: Ctx, f: Any) -> list[Verdict]:
    ids = {str(f.get("eins"))} if f.get("eins") else {str(x) for x in f.getlist("id")}
    out = [v for v in c.hub.wishcheck.rows() if v.key in ids and v.state != OPEN and (c.admin or c.uid in v.owners)]
    if not out:
        raise ArrError("Es ist nichts ausgewählt.")
    return out


@router.post("/wuensche/schliessen")
async def close(c: Ctx = Depends(ctx)) -> Response:
    done, failed = [], []
    for v in verdicts(c, await c.form()):
        try:
            done.append(await c.hub.wishcheck.close(v, c.uid))
        except ArrError as e:
            failed.append(f"{v.title}: {e}")
    c.view.forget()
    text = done[0] if len(done) == 1 else f"{len(done)} Wünsche bearbeitet."
    return c.note(text + (" Nicht geklappt: " + "; ".join(failed[:4]) if failed else ""), not failed, refresh="neu")


@router.post("/wuensche/offen")
async def leave_open(c: Ctx = Depends(ctx)) -> Response:
    f = await c.form()
    for v in verdicts(c, f):
        c.hub.wishcheck.keep(v, f.get("an") != "0")
    return c.note("Bleibt offen und wird weiter gesucht." if f.get("an") != "0" else "Steht wieder in der Liste.", refresh="neu")


@router.post("/wuensche/pruefung-schalter")
async def switch(c: Ctx = Depends(admin)) -> Response:
    c.hub.wishcheck.auto = "auto" in await c.form()
    return c.note("Erfüllte Wünsche werden ab jetzt von allein geschlossen." if c.hub.wishcheck.auto else "Erfüllte Wünsche schließt nur noch ihr selbst.")
