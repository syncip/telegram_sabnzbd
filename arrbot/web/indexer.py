"""Page "Indexer": limits and use, who may search when, direct search, the counting post."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from ..core.indexers import GRAB, KINDS, RESERVES, US, Indexer
from ..sources import newznab
from ..sources.arr import ArrError
from ..sources.newznab import Nzb
from ..sources.sabnzbd import SabError
from . import zaehler
from .server import Ctx, admin

router = APIRouter()
SOURCES = {"indexer": "Limit vom Indexer gemeldet", "eigen": "Limit selbst eingetragen", "angenommen": "Limit unbekannt, 200 angenommen", "": ""}


async def rows(c: Ctx) -> list[dict]:
    pool, out = c.hub.indexer, []
    for i in pool.all():
        s, g = pool.count(i), pool.count(i, GRAB)
        who = [(US, s.ours), *((k, n) for k, n in s.who.items() if k != US)]
        if s.others_known and (rest := s.used - sum(n for _, n in who)) > 0:
            who.append(("alle anderen" if len(who) == 1 else "ohne Zählstelle", rest))
        out.append({"i": i, "s": s, "g": g, "who": who, "state": pool.state(i), "left": pool.left_for_us(i), "source": SOURCES[s.source],
                    "kinds": ", ".join(KINDS[k] for k in i.kinds)})
    return out


@router.get("/indexer")
async def page(c: Ctx = Depends(admin)) -> Response:
    pool = c.hub.indexer
    unknown = []
    for svc in (c.hub.radarr, c.hub.sonarr):
        if svc is not None and pool.all() and await pool.of_arr(svc) is None:
            unknown.append(svc.kind)
    return c.page("indexer.html", "indexer", "Indexer", rows=await rows(c), kinds=KINDS, reserve=pool.reserve,
                  reserves=sorted({*RESERVES, pool.reserve}), posts=pool.posts, base=str(c.request.base_url).rstrip("/"), unknown=unknown,
                  sab=c.hub.sab is not None, pilot=c.hub.pilot is not None)


@router.get("/teil/indexer")
async def part(c: Ctx = Depends(admin)) -> Response:
    return c.html("indexer_teil.html", rows=await rows(c))


def number(raw: Any) -> int | None:
    raw = str(raw or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise ArrError("Das Limit muss eine Zahl sein (leer = der Indexer sagt es selbst).")
    return min(int(raw), 1_000_000)


async def fields(c: Ctx, old: Indexer | None) -> dict:
    f = await c.form()
    url, key = str(f.get("url") or "").strip().rstrip("/"), str(f.get("api_key") or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    try:
        if not httpx.URL(url).host:
            raise httpx.InvalidURL("")
    except httpx.InvalidURL:
        raise ArrError("Bitte die Adresse des Indexers eintragen, z. B. https://api.beispiel.de") from None
    key = key or (old.api_key if old else "")
    if not key:
        raise ArrError("Bitte den API-Schlüssel eintragen.")
    kinds = [k for k in KINDS if f.get(f"kind_{k}")]
    if not kinds:
        raise ArrError("Wofür soll der Indexer zuständig sein? Mindestens eins auswählen.")
    return {"name": " ".join(str(f.get("name") or "").split())[:40] or httpx.URL(url).host, "url": url, "api_key": key, "kinds": kinds,
            "max_searches": number(f.get("max_searches")), "max_grabs": number(f.get("max_grabs"))}


def find(c: Ctx, ix: int) -> Indexer:
    if (i := c.hub.indexer.get(ix)) is None:
        raise HTTPException(404, "Diesen Indexer gibt es nicht mehr.")
    return i


@router.post("/indexer")
async def add(c: Ctx = Depends(admin)) -> Response:
    v = await fields(c, None)
    if any(i.url == v["url"] for i in c.hub.indexer.all()):
        raise ArrError("Diesen Indexer gibt es schon.")
    c.hub.indexer.add(**v)
    return c.go("/indexer")


@router.get("/indexer/{ix}")
async def edit(ix: int, c: Ctx = Depends(admin)) -> Response:
    return c.html("indexer_form.html", i=find(c, ix), kinds=KINDS)


@router.post("/indexer/{ix}")
async def save(ix: int, c: Ctx = Depends(admin)) -> Response:
    i = find(c, ix)
    v = await fields(c, i)
    c.hub.indexer.change(ix, **{k: x for k, x in v.items() if x != getattr(i, k)} or {"name": i.name})
    return c.go("/indexer")


@router.post("/indexer/{ix}/schalten")
async def switch(ix: int, c: Ctx = Depends(admin)) -> Response:
    i = find(c, ix)
    c.hub.indexer.change(ix, enabled=int(not i.enabled), **({} if i.enabled else {"blocked_until": 0, "error": ""}))
    return c.note(f"{i.name} ist {'aus' if i.enabled else 'an'}.", refresh="neu")


@router.post("/indexer/{ix}/weg")
async def remove(ix: int, c: Ctx = Depends(admin)) -> Response:
    c.hub.indexer.remove(find(c, ix).id)
    return c.go("/indexer")


@router.post("/indexer-test")
async def test(c: Ctx = Depends(admin)) -> Response:
    out = [await c.hub.indexer.test(i) for i in c.hub.indexer.all() if i.enabled and not i.blocked]
    r = c.html("indexer_test.html", out=out)
    r.headers["HX-Trigger"] = "neu"
    return r


@router.post("/indexer-reserve")
async def reserve(c: Ctx = Depends(admin)) -> Response:
    raw = str((await c.form()).get("reserve") or "")
    if not raw.isdigit() or int(raw) > 95:
        raise HTTPException(400, "Diese Angabe passt nicht.")
    c.hub.indexer.reserve = int(raw)
    return c.note(f"{raw} % bleiben für Radarr und Sonarr frei.", refresh="neu")


@router.post("/indexer-zaehlstelle")
async def post_switch(c: Ctx = Depends(admin)) -> Response:
    on = (await c.form()).get("an") == "1"
    c.hub.db.set("indexer_posts", zaehler.new_keys() if on else {})
    return c.go("/indexer#zaehlstelle")


# ---- direct search ------------------------------------------------------------------------------------------------
@router.post("/indexer-suche")
async def search(c: Ctx = Depends(admin)) -> Response:
    text = " ".join(str((await c.form()).get("q") or "").split())[:120]
    if len(text) < 2:
        raise ArrError("Bitte einen Titel eingeben.")
    found, notes = [], []
    for i, items, why in await c.hub.indexer.search(text):
        if why:
            notes.append(f"{i.name}: {why}")
        found += [(i, n) for n in items]
    found.sort(key=lambda x: (newznab.is_german(x[1].title), newznab.resolution(x[1].title)), reverse=True)
    c.view.show("direkt", [n for _, n in found[:60]])
    return c.html("indexer_treffer.html", text=text, notes=notes, total=len(found),
                  rows=[{"n": n, "i": i, "at": at, "kind": kind_of(n), "res": newznab.resolution(n.title), "de": newznab.is_german(n.title)}
                        for at, (i, n) in enumerate(found[:60])])


def kind_of(n: Nzb) -> str:
    c = [x // 1000 for x in n.cats if x < 100_000]
    return "movie" if 2 in c else "series" if 5 in c else "book" if 7 in c else ""


@router.post("/indexer-laden/{at}")
async def load(at: int, c: Ctx = Depends(admin)) -> Response:
    """Into SABnzbd, in the category of Radarr/Sonarr: they import it if they know the title."""
    items = c.view.shown.get("direkt") or []
    if not 0 <= at < len(items):
        raise HTTPException(409, "Die Liste ist zu alt. Bitte neu suchen.")
    n = items[at]
    svc = {"movie": c.hub.radarr, "series": c.hub.sonarr, "book": c.tools.chaptarr}.get(kind_of(n))
    if c.hub.sab is None or c.hub.pilot is None:
        raise ArrError("Dafür müssen SABnzbd und die eigene Suche eingeschaltet sein.")
    if not c.hub.indexer.may_grab(n.indexer):
        raise ArrError("Das Download-Limit dieses Indexers ist für heute aufgebraucht.")
    cat = await c.hub.pilot.category(svc) if svc else None
    try:
        await c.hub.sab.add_url(n.url, n.title, cat or "*")
    except SabError as e:
        raise ArrError(str(e)) from None
    c.hub.indexer.grabbed(n.indexer)
    return c.note("Lädt. " + (f"{svc.kind} sortiert es ein, wenn der Titel dort bekannt ist." if cat and svc else "Es wird nicht von allein einsortiert."))
