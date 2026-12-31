"""Page "Aufräumen": four lists, what is protected, the full list before anything is deleted, rules."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from ..core import tidy
from ..core.tidy import DOUBLE, LISTS, NEVER, SEEN, STALE
from ..sources.arr import ArrError
from . import doppelt
from .server import Ctx, admin

log = logging.getLogger(__name__)
router = APIRouter()

DAYS = {90: "3 Monate", 180: "6 Monate", 365: "1 Jahr", 730: "2 Jahre"}
PER = 200
ASK = """Der Nutzer beschreibt eine Aufräumregel für seine Filmsammlung. Antworte nur mit JSON:
{"what": "watched" | "unwatched" | "stale", "kind": "movie" | "series" | "all", "days": Zahl, "low_space_gb": Zahl oder null}
watched = alle haben es gesehen, unwatched = nie jemand, stale = früher gesehen, aber lange nicht mehr. Unklar oder etwas anderes: {}"""


@dataclass
class Line:
    id: str
    name: str
    info: str
    size: int
    locked: str = ""
    keep: str = ""  # service:id for "Immer behalten"
    kept: bool = False
    url: str = ""


def days_of(raw: object, what: str) -> int:
    return int(str(raw)) if str(raw).isdigit() and int(str(raw)) in DAYS else 365 if what == STALE else 180


async def load(c: Ctx, what: str, days: int, fresh: bool = False) -> list[Line]:
    out = []
    report = await (c.hub.report.fresh() if fresh else c.hub.report.get())
    if report is None:
        raise ArrError(c.hub.report.error or "Die Bibliothek wird noch gelesen. Bitte einen Moment warten.")
    kept = c.hub.rules.kept()
    for t in tidy.pick(report, what, days):
        when = f"zuletzt {c.view.ago(t.last_viewed)}" if t.last_viewed else f"geladen {c.view.ago(t.added)}" if t.added else ""
        out.append(Line(f"{t.service}:{t.arr_id}", t.name, f"{'Film' if t.kind == 'movie' else 'Serie'}, {when}", int(t.size), c.hub.locked(t, c.uid),
                        f"{t.service}:{t.arr_id}", (t.service, t.arr_id) in kept, f"/titel/{t.kind}/{t.arr_id}"))
    return out


async def data(c: Ctx, what: str, days: int) -> dict:
    """Never waits long: what is not known yet is read in the background, the page follows by itself."""
    error, counts, lines, twice, state = "", {}, [], {}, c.hub.report
    if what == DOUBLE:
        if state.stale:
            state.start()
        twice = await doppelt.data(c, c.request.query_params)
        report = state.value
    else:
        if c.hub.twice.stale:  # most people look at that list next
            c.hub.twice.start()
        report = await state.get()
    if report is not None:
        counts = {k: len(tidy.pick(report, k, days_of(days if k == what else 0, k))) for k in (SEEN, STALE, NEVER)}
        error = "; ".join(report.errors)
        if what != DOUBLE:
            lines = await load(c, what, days)
    if state.error and what != DOUBLE:
        error = state.error
    if d := doppelt.known(c):
        counts[DOUBLE] = len(d.groups)
    elif c.hub.compare.last.get("counts"):  # the last comparison knows it without asking the server again
        counts[DOUBLE] = sum(r.copies for r in c.hub.compare.rows())
    linked = {a.user_id for a in c.hub.servers.accounts()}
    return {**twice, "what": what, "days": days, "all_days": DAYS, "lists": LISTS, "counts": counts, "lines": lines[:PER], "total": len(lines), "error": error,
            "missing": [u.name or str(u.id) for u in c.users.users.values() if c.users.is_allowed(u.id) and u.id not in linked],
            "linked": len(linked), "stoppt": what in (STALE, NEVER) and bool(report and report.failed),
            "liest": what != DOUBLE and state.running, "liest_erst": report is None, "liest_was": state.progress}


def rules_data(c: Ctx) -> dict:
    return {"rules": [(r, tidy.rule_text(r)) for r in c.hub.rules.rules()], "kept": c.hub.rules.kept_titles()}


@router.get("/aufraeumen")
async def page(c: Ctx = Depends(admin), liste: str = SEEN, tage: str = "") -> Response:
    what = liste if liste in LISTS else SEEN
    d = await data(c, what, days_of(tage, what))
    if c.hx:
        return c.html("aufraeumen_teil.html", **d)
    return c.page("aufraeumen.html", "aufraeumen", "Aufräumen", **d, **rules_data(c))


@router.get("/aufraeumen/liest")
async def reading(c: Ctx = Depends(admin)) -> Response:
    if c.hub.report.running:
        return c.html("aufraeumen_sucht.html", url="/aufraeumen/liest", fortschritt=c.hub.report.progress, erstes=c.hub.report.value is None)
    return Response("", headers={"HX-Trigger": "neu"})


@router.post("/aufraeumen/pruefen")
async def check(c: Ctx = Depends(admin)) -> Response:
    """Everything that would be deleted, title by title."""
    f = await c.form()
    what, days = str(f.get("liste")), days_of(f.get("tage"), str(f.get("liste")))
    hits = await chosen(c, f, what, days)
    if not hits:
        raise ArrError("Es ist nichts ausgewählt.")
    return c.html("aufraeumen_frage.html", hits=hits, what=what, days=days, size=sum(x.size for x in hits))


async def chosen(c: Ctx, f, what: str, days: int, fresh: bool = False) -> list[Line]:
    if what not in LISTS or what == DOUBLE:
        raise HTTPException(400, "Diese Angabe passt nicht.")
    ids = {str(x) for x in f.getlist("id")}
    return [x for x in await load(c, what, days, fresh) if x.id in ids and not x.locked]


@router.post("/aufraeumen/loeschen")
async def delete(c: Ctx = Depends(admin)) -> Response:
    """Looked at again before deleting: only what is still in the list and not protected."""
    f = await c.form()
    what, days = str(f.get("liste")), days_of(f.get("tage"), str(f.get("liste")))
    hits = await chosen(c, f, what, days, fresh=True)
    ids = {x.id for x in hits}
    failed = await c.hub.delete_titles([t for t in c.hub.report.value.titles if f"{t.service}:{t.arr_id}" in ids])
    c.view.forget()
    c.hub.compare.soon()
    log.info("Aufgeräumt von %s: %s Titel, %s nicht", c.uid, len(hits) - len(failed), len(failed))
    done, asked = len(hits) - len(failed), len(set(f.getlist("id")))
    text = f"{done} gelöscht." + (f" {asked - len(hits)} passen nicht mehr und bleiben." if asked > len(hits) else "")
    return c.note(text + (" Nicht gelöscht: " + "; ".join(failed[:4]) if failed else ""), not failed, refresh="neu")


@router.post("/aufraeumen/behalten")
async def keep(c: Ctx = Depends(admin)) -> Response:
    f = await c.form()
    service, _, raw = str(f.get("titel") or "").partition(":")
    if service not in ("radarr", "sonarr") or not raw.isdigit():
        raise HTTPException(400, "Diese Angabe passt nicht.")
    if f.get("an") == "0":
        c.hub.rules.unkeep(service, int(raw))
        text = "Der Titel darf wieder aufgeräumt werden."
    else:
        c.hub.rules.keep(service, int(raw), str(f.get("name") or "")[:200])
        text = "Bleibt für immer."
    return c.note(text, refresh="neu, regeln")


# ---- rules --------------------------------------------------------------------------------------------------------------
@router.get("/teil/regeln")
async def rules(c: Ctx = Depends(admin)) -> Response:
    return c.html("aufraeumen_regeln.html", **rules_data(c))


@router.post("/aufraeumen/regel")
async def add_rule(c: Ctx = Depends(admin)) -> Response:
    text = str((await c.form()).get("text") or "").strip()[:300]
    rule = tidy.rule_from(text, c.hub.cfg.disk_warn_gb)
    if rule is None and c.hub.has_ai and text:
        rule = await by_ai(c, text)
    if rule is None:
        raise ArrError("Das habe ich nicht verstanden. Zum Beispiel: „Filme, die alle gesehen haben, nach 60 Tagen löschen“.")
    if any((r.what, r.kind, r.days, r.low_space_gb) == (rule["what"], rule["kind"], rule["days"], rule["low_space_gb"]) for r in c.hub.rules.rules()):
        raise ArrError("Diese Regel gibt es schon.")
    c.hub.rules.add(**rule)
    return c.note("Die Regel gilt ab jetzt. Geprüft wird jeden Tag um 11 Uhr." + ("" if rule["auto"] else " Vor dem Löschen kommt eine Frage."),
                  refresh="regeln")


async def by_ai(c: Ctx, text: str) -> dict | None:
    """Never decides about deleting without a question: `auto` only comes from the words themselves (tidy.rule_from) or the switch."""
    try:
        raw = (await c.hub.think(c.uid, ASK, text)).text or ""
        got = json.loads(re.search(r"\{.*\}", raw, re.S)[0])  # type: ignore[index]
        days, space = int(got["days"]), got.get("low_space_gb")
        if got["what"] in ("watched", "unwatched", "stale") and got["kind"] in ("movie", "series", "all") and 1 <= days <= 3650:
            return {"what": got["what"], "kind": got["kind"], "days": days, "low_space_gb": int(space) if space else None, "auto": False}
    except Exception as e:  # noqa: BLE001 - any answer that does not fit means: not understood
        log.info("Regel nicht verstanden: %s", e)
    return None


@router.post("/aufraeumen/regel/{rid}")
async def change_rule(rid: int, c: Ctx = Depends(admin)) -> Response:
    do = (await c.form()).get("was")
    if do == "weg":
        c.hub.rules.remove(rid)
        return c.note("Die Regel ist entfernt.", refresh="regeln")
    if do not in ("auto", "fragen"):
        raise HTTPException(400, "Diese Angabe passt nicht.")
    c.hub.rules.set_auto(rid, do == "auto")
    return c.note("Diese Regel löscht jetzt ohne Nachfrage." if do == "auto" else "Diese Regel fragt jetzt vor dem Löschen.", refresh="regeln")


@router.post("/aufraeumen/regeln-pruefen")
async def run_rules(c: Ctx = Depends(admin)) -> Response:
    n = await c.hub.run_cleanup(c.uid)
    return c.note(f"{n} Titel passen. Die Liste steht unter „Meldungen“." if n else "Keine Regel trifft gerade etwas.")
