"""Page "Abgleich": what the profile wants, what Radarr/Sonarr say, what Plex and Jellyfin show."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from ..core import compare as cmp
from ..core.compare import DOUBLE, DOUBT, FOREIGN, HIDDEN, LANGUAGE, RES, RESULTS, Row
from ..core.german import confirmed
from ..core.overview import parse
from ..sources.arr import ArrError
from .server import Ctx, admin

router = APIRouter()
ORDER = [HIDDEN, LANGUAGE, DOUBT, RES, DOUBLE, FOREIGN]
SHOWN = 100
ACTIONS = {HIDDEN: "Eintragen", LANGUAGE: "Neue Version suchen", RES: "Bessere suchen", FOREIGN: "Übernehmen"}
SWITCHES = {"rescan": "Geladenes in Plex und Jellyfin eintragen, wenn es dort nicht zu sehen ist (liest nur den Ordner ein)", "language": "Neue Version suchen, wenn die Sprache fehlt",
            "better": "Bessere Version suchen, wenn die Auflösung zu niedrig ist",
            "adopt": "Titel, die nur auf dem Medienserver sind, in Radarr oder Sonarr übernehmen"}


@dataclass
class Line:
    r: Row
    note: str
    fine: bool
    loading: bool


def lines(c: Ctx, code: str = "") -> tuple[list[Line], dict[str, int], int]:
    """The findings (code: only these), how many of each kind, how many were left as they are."""
    p, swaps = c.hub.compare, c.hub.compare.swaps()
    states = {(s["key"], s["code"]): s for s in p.db.all("SELECT * FROM compare_state")}
    out, counts, fine = [], {}, 0
    for r in p.rows():
        s = states.get((r.key, r.code))
        if r.code == cmp.OK:
            continue
        if s and s["fine"]:
            fine += 1
            if code != "gelassen":
                continue
        else:
            counts[r.code] = counts.get(r.code, 0) + 1
            if code and r.code != code:
                continue
        out.append(Line(r, s["note"] if s else "", bool(s and s["fine"]), r.key in swaps))
    out.sort(key=lambda x: (ORDER.index(x.r.code), c.view.sort_key(x.r.title)))
    return out, counts, fine


def data(c: Ctx, art: str) -> dict:
    p = c.hub.compare
    all_, counts, fine = lines(c, art)
    last = p.last
    return {"lines": all_[:SHOWN], "total": len(all_), "counts": counts, "fine": fine, "art": art, "results": RESULTS, "order": ORDER, "actions": ACTIONS,
            "last": last, "at": c.view.ago(last["at"]) if last.get("at") else "", "running": p.running, "listen": c.hub.listener.ready,
            "good": last.get("counts", {}).get(cmp.OK, 0), "names": c.hub.servers.names, "used": p.used()}


@router.get("/abgleich")
async def page(c: Ctx = Depends(admin), art: str = "") -> Response:
    return c.page("abgleich.html", "bibliothek", "Abgleich", opt=c.hub.compare.options, switches=SWITCHES, ready=c.hub.compare.ready, **data(c, art))


@router.get("/teil/abgleich")
async def part(c: Ctx = Depends(admin), art: str = "") -> Response:
    return c.html("abgleich_teil.html", **data(c, art))


@router.post("/abgleich")
async def run(c: Ctx = Depends(admin)) -> Response:
    p = c.hub.compare
    if not p.ready:
        raise ArrError("Verbinde zuerst Plex unter „Mein Konto“ oder trag Jellyfin in den Einstellungen ein.")
    if not p.running:
        c.hub.run_later(p.run())
    return c.note("Der Abgleich läuft. Die Liste erneuert sich von allein.", refresh="laeuft")


@router.post("/abgleich-schalter")
async def switches(c: Ctx = Depends(admin)) -> Response:
    f = await c.form()
    raw = str(f.get("max") or "")
    if not raw.isdigit() or int(raw) > 50:
        raise HTTPException(400, "Bitte eine Zahl von 0 bis 50 eintragen.")
    c.hub.compare.options = {**{k: k in f for k in SWITCHES}, "max": int(raw)}
    return c.note("Gespeichert.")


def find(c: Ctx, kind: str, ext: int) -> Row:
    if (r := c.hub.compare.row(f"{kind}:{ext}")) is None:
        raise HTTPException(404, "Dieser Titel ist nicht mehr in der Liste.")
    return r


@router.post("/abgleich/{kind}/{ext}")
async def act(kind: str, ext: int, c: Ctx = Depends(admin)) -> Response:
    """The button of a row."""
    p, r = c.hub.compare, find(c, kind, ext)
    if r.code == HIDDEN:
        await p.rescan([(r, p.state(r.key, r.code))])
        text = "Wird auf dem Medienserver eingetragen. In etwa zehn Minuten wird noch einmal verglichen."
    elif r.code == FOREIGN:
        text = await p.adopt(r)
    else:
        text = await p.search(r, by_hand=True)
    c.view.forget()
    return c.note(text, refresh="neu")


@router.post("/abgleich/{kind}/{ext}/lassen")
async def leave(kind: str, ext: int, c: Ctx = Depends(admin)) -> Response:
    r = find(c, kind, ext)
    on = (await c.form()).get("an") != "0"
    c.hub.compare.leave(r.key, r.code, on)
    return c.note(f"„{r.title}“ bleibt so." if on else f"„{r.title}“ steht wieder in der Liste.", refresh="neu")


@router.post("/abgleich/{kind}/{ext}/deutsch")
async def is_german(kind: str, ext: int, c: Ctx = Depends(admin)) -> Response:
    """Somebody listened: only the label is wrong."""
    r = find(c, kind, ext)
    if r.arr_id is None:
        raise HTTPException(404, "Dieser Titel ist nicht mehr in der Liste.")
    confirmed.add(r.kind, r.arr_id)
    c.hub.compare.leave(r.key, r.code)
    c.hub.media_state["report"] = None
    return c.note(f"Gemerkt: „{r.title}“ ist auf Deutsch.", refresh="neu")


@router.post("/abgleich/{kind}/{ext}/hoeren")
async def listen(kind: str, ext: int, c: Ctx = Depends(admin)) -> Response:
    r = find(c, kind, ext)
    if not c.hub.listener.ready:
        raise ArrError(c.hub.listener.why_not())
    if r.arr_id is None:
        raise HTTPException(404, "Dieser Titel ist nicht mehr in der Liste.")
    c.hub.run_later(hear(c, r))
    return c.note("Hört hinein. Das Ergebnis kommt unter „Meldungen“.")


async def hear(c: Ctx, r: Row) -> None:
    await c.hub.hear_title(c.uid, "m" if r.kind == "movie" else "s", r.arr_id or 0)
    c.hub.compare.soon()


def for_title(c: Ctx, kind: str, item: dict) -> dict:
    """The block on the page of one title."""
    r = c.hub.compare.row(f"{kind}:{item.get('tmdbId' if kind == 'movie' else 'tvdbId')}")
    if r is None:
        return {}
    s = c.hub.compare.state(r.key, r.code)
    at = parse(c.hub.compare.last.get("at"))
    return {"r": r, "note": s["note"], "badge": RESULTS[r.code], "servers": " und ".join(c.hub.servers.names),
            "at": c.view.ago(at.isoformat()) if at else ""}
