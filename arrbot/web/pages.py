"""The daily pages: overview, wishes, library, one title, downloads, calendar."""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Iterator

from fastapi import APIRouter, Depends
from fastapi.responses import RedirectResponse, Response
from starlette.exceptions import HTTPException

from ..ai.llm import ToolCall
from ..ai.tools import resume_search
from ..core import autopilot, debuglog, downloads, extras, german, langpick
from ..core.books import has_file
from ..core.overview import LOADING, PAUSED, PROBLEM, SEARCHING, UPCOMING, Wish, movie_day, parse, res_label, resolution
from ..core.state import utcnow
from ..core.wishcheck import wanted_book
from ..sources.arr import ArrError
from ..sources.sabnzbd import SabError
from ..sources.tmdb import TmdbError
from . import abgleich, front, links
from .admin import answer
from .server import Ctx, admin, ctx, remote_poster

log = logging.getLogger(__name__)
router = APIRouter()

SEARCH_PAUSE = timedelta(minutes=10)  # a title is searched by hand at most this often (every search costs indexer limit)
SEARCH_MANY = 20  # "Alle Offenen jetzt suchen"
STATES = {SEARCHING: ("wird gesucht", "warn"), LOADING: ("lädt", "load"), UPCOMING: ("noch nicht erschienen", "off"),
          PROBLEM: ("Problem", "bad"), PAUSED: ("pausiert", "off")}


@contextmanager
def logged(c: Ctx, text: str) -> Iterator[None]:
    """Searches started here are followed until they are done, so "nothing found" is said right away."""
    token = debuglog.LOG.begin(c.uid, f"Webseite: {text}", "🌐")
    try:
        yield
    finally:
        debuglog.LOG.end(token)


def mine(c: Ctx) -> int | None:
    """Admins see everything, everybody else their own wishes."""
    return None if c.admin or c.request.query_params.get("alle") == "1" else c.uid


def names(c: Ctx, owners: list[int]) -> str:
    """Who asked for it – only for admins."""
    return ", ".join(c.users.name(o) for o in owners) if c.admin else ""


# ---- overview ----------------------------------------------------------------------------------------------------
@router.get("/")
async def overview(c: Ctx = Depends(ctx)) -> Response:
    return c.page("uebersicht.html", "uebersicht", "Übersicht", **await overview_data(c))


@router.get("/teil/uebersicht")
async def overview_part(c: Ctx = Depends(ctx)) -> Response:
    return c.html("uebersicht_teil.html", **await overview_data(c))


async def overview_data(c: Ctx) -> dict:
    wishes = await c.view.wishes(None if c.admin else c.uid)
    snap = await c.view.downloads()
    count = {s: sum(w.state == s for w in wishes) for s in STATES}
    boxes = c.hub.db.messages(c.uid, 5, open_only=True)
    state = c.hub.condition
    if c.admin and state.stale:
        state.start()  # in the background: shown with the next look
    arrived = c.view.arrived_today(None if c.admin else c.uid)
    return {"condition": [p for p in state.value.points if p.level == "bad"] if c.admin and state.value else [], "count": count, "arrived": arrived, "boxes": boxes, "problems": [w for w in wishes if w.state == PROBLEM][:4],
            "plan": [w for w in wishes if w.state == SEARCHING][:8], "searching": count[SEARCHING],
            "active": [i for i in snap.items if i.state in (downloads.DOWNLOADING, downloads.IMPORTING)
                       and (c.admin or c.uid in i.owners)][:3],
            "coming": [w for w in wishes if w.state == UPCOMING][:5], "need": count[PROBLEM] + len(boxes),
            "errors": list(c.view.errors.values()), "today": datetime.now(c.hub.tz), "names": lambda o: names(c, o),
            "site_problems": c.hub.cfg.gaps + c.hub.cfg.problems if c.admin else [], "telegram_error": c.site.telegram_error if c.admin else ""}


@router.get("/teil/fuss")
async def footer(c: Ctx = Depends(ctx)) -> Response:
    snap = await c.view.downloads()
    left = sum(i.mb_left for i in snap.items) * 2**20
    try:
        disks = await c.view.cached("disks", lambda: extras.disks(c.hub.radarr, c.hub.sonarr, c.tools.chaptarr), 600)
    except ArrError:
        disks = []
    return c.html("fuss.html", snap=snap, left=left, disks=disks, warn=c.hub.cfg.disk_warn_gb * 2**30, unread=c.hub.db.unread(c.uid),
                  errors=list(c.view.errors.values()) if c.admin else [])


# ---- wishes ----------------------------------------------------------------------------------------------------------
@router.get("/wuensche")
async def wishes(c: Ctx = Depends(ctx), stand: str = "", alle: str = "") -> Response:
    items = await c.view.wishes(mine(c))
    data = {"items": [w for w in items if not stand or w.state == stand], "all": len(items), "stand": stand, "alle": alle,
            "count": {s: sum(w.state == s for w in items) for s in STATES}, "states": STATES, "names": lambda o: names(c, o),
            "plan": plan_text(c), "waiting": [w for w in c.hub.store.state.waiting if c.admin or w["chat_id"] == c.uid],
            "held": held(c), "may_delete": lambda w: may_delete(c, w), "found": {v.key: v for v in c.hub.wishcheck.closable(mine(c))}}
    if c.hx and c.request.headers.get("hx-target") == "liste":
        return c.html("wuensche_teil.html", **data)
    return c.page("wuensche.html", "wuensche", "Wünsche", **data)


def may_delete(c: Ctx, w: Wish) -> bool:
    """The same rights as in the bot. A book wish is only a note here: everybody may take back their own."""
    return c.admin or (c.uid in w.owners if w.kind == "book" else c.may("delete") or (c.may("delete_own") and c.uid in w.owners))


def held(c: Ctx) -> list[Any]:
    """Wishes that wait for the admin's yes."""
    return [p for p in c.hub.approvals.pending() if c.admin or p.user_id == c.uid]


def span(minutes: int) -> str:
    if minutes % 1440 == 0:
        d = minutes // 1440
        return "1 Tag" if d == 1 else f"{d} Tage"
    return f"{minutes // 60} Std" if minutes % 60 == 0 else f"{minutes} Min"


def plan_text(c: Ctx) -> list[tuple[str, str]]:
    """The search plan as tiles: (when, after which try)."""
    if c.hub.pilot is None:
        return []
    out = [("sofort", "Radarr und Sonarr")]
    out += [(span(m), f"nach Versuch {i}" + (" und jedem weiteren" if i == len(c.hub.pilot.plan) else ""))
            for i, m in enumerate(c.hub.pilot.plan, 1)]
    return out + [(f"alle {span(c.hub.pilot.rare)}", f"nach {autopilot.OLD_TRIES} Versuchen")]


def may_touch(c: Ctx, owners: list[int]) -> bool:
    return c.admin or c.uid in owners


async def owned(c: Ctx, kind: str, arr_id: int) -> tuple[Any, dict, list[int]]:
    """(service, title, owners); 403 if it is not the user's own title."""
    if kind not in ("movie", "series"):
        raise HTTPException(404, "Diese Seite gibt es nicht.")
    svc = c.tools._svc(kind)
    item = await svc.get(arr_id)
    owners = c.view.owners(kind, item)
    if not may_touch(c, owners):
        raise HTTPException(403, "Das ist nicht dein Titel.")
    return svc, item, owners


async def search_title(c: Ctx, kind: str, arr_id: int) -> str:
    """"Jetzt suchen": Radarr/Sonarr search the monitored, missing parts now. No limit is used: the wish exists already."""
    svc, item, _ = await owned(c, kind, arr_id)
    key = f"{'radarr' if kind == 'movie' else 'sonarr'}:{arr_id}"
    last = parse(c.hub.db.get(f"search:{key}"))
    if last and utcnow() - last < SEARCH_PAUSE:
        raise ArrError(f"{item['title']}: Die letzte Suche ist noch keine {SEARCH_PAUSE.seconds // 60} Minuten her.")
    with logged(c, f"{item['title']} jetzt suchen"):
        if key in c.hub.store.state.paused:
            text = await c.tools.resume(c.uid, kind, arr_id)
        elif kind == "movie":
            if not item.get("monitored"):
                await svc.monitor(item)
            await svc.search(arr_id)
            text = f"{item['title']}: Radarr sucht jetzt."
        else:
            missing = [e for e in await svc.episodes(arr_id) if e.get("monitored") and not e.get("hasFile")
                       and (at := parse(e.get("airDateUtc"))) and at <= utcnow() and e.get("seasonNumber", 0) > 0]
            if not missing:
                return f"{item['title']}: Es fehlt keine erschienene Folge."
            await search_episodes(svc, arr_id, missing)
            text = f"{item['title']}: Sonarr sucht {len(missing)} Folge{'n' if len(missing) != 1 else ''}."
    c.hub.db.set(f"search:{key}", utcnow().isoformat())
    c.hub.db.event(key, "Neue Suche gestartet")
    c.view.forget()
    return text


async def search_book(c: Ctx, w: Wish) -> str:
    if not may_touch(c, w.owners):
        raise HTTPException(403, "Das ist nicht dein Titel.")
    if not w.arr_id:
        raise ArrError(f"{w.title}: Chaptarr lädt noch die Buchdaten, danach wird von allein gesucht.")
    last = parse(c.hub.db.get(f"search:chaptarr:{w.arr_id}"))
    if last and utcnow() - last < SEARCH_PAUSE:
        raise ArrError(f"{w.title}: Die letzte Suche ist noch keine {SEARCH_PAUSE.seconds // 60} Minuten her.")
    await c.tools.chaptarr.want(w.arr_id)
    c.hub.db.set(f"search:chaptarr:{w.arr_id}", utcnow().isoformat())
    c.view.forget()
    return f"{w.title}: Chaptarr sucht jetzt."


async def search_episodes(svc: Any, series_id: int, missing: list[dict]) -> None:
    """A wholly missing season as season pack, else episode by episode. Changes no monitoring."""
    by: dict[int, list[dict]] = {}
    for e in missing:
        by.setdefault(e["seasonNumber"], []).append(e)
    single = []
    for n, eps in sorted(by.items()):
        total = [e for e in await svc.episodes(series_id, n) if (at := parse(e.get("airDateUtc"))) and at <= utcnow()]
        if len(eps) >= max(3, len(total)):
            await svc.command("SeasonSearch", seriesId=series_id, seasonNumber=n)
        else:
            single += [e["id"] for e in eps]
    await svc.search_episodes(single)


@router.post("/suchen/{kind}/{arr_id}")
async def search_now(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    return c.note(await search_title(c, kind, arr_id), refresh="neu")


@router.post("/suchen/alle")
async def search_all(c: Ctx = Depends(ctx)) -> Response:
    """The open wishes with the fewest tries first; not all at once, every search costs indexer limit."""
    return await search_some(c, [w for w in await c.view.wishes(None if c.admin else c.uid) if w.state == SEARCHING])


async def search_some(c: Ctx, wishes: list[Wish]) -> Response:
    todo = sorted(wishes, key=lambda w: w.tries)[:SEARCH_MANY]
    done, last = 0, ""
    for w in todo:
        try:
            await (search_book(c, w) if w.kind == "book" else search_title(c, w.kind, w.arr_id))
            done += 1
        except ArrError as e:
            last = str(e)
    if not done:
        return c.note(last or "Es gibt keine offenen Wünsche.", not last)
    return c.note(f"{done} Suche{'n' if done != 1 else ''} gestartet." + (f" Höchstens {SEARCH_MANY} auf einmal, wegen der Indexer-Limits." if len(wishes) > len(todo) else "")
                  + (f" {len(todo) - done} nicht: {last}" if last else ""),
                  refresh="neu")


@router.post("/pause/{kind}/{arr_id}")
async def pause(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    raw = str((await c.form()).get("tage") or "")
    await c.tools.pause(c.uid, kind, arr_id, int(raw) if raw.isdigit() and 0 < int(raw) < 400 else None)
    c.view.forget()
    return c.note("Die Suche ist pausiert.", refresh="neu")


@router.post("/weiter/{kind}/{arr_id}")
async def go_on(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    key = f"{'radarr' if kind == 'movie' else 'sonarr'}:{arr_id}"
    if key in c.hub.store.state.paused:
        with logged(c, "Suche fortsetzen"):
            await c.tools.resume(c.uid, kind, arr_id)
    else:
        svc, _, _ = await owned(c, kind, arr_id)
        with logged(c, "Suche fortsetzen"):
            await resume_search(svc, arr_id)
    c.view.forget()
    return c.note("Die Suche läuft wieder.", refresh="neu")


@router.post("/loeschen/{kind}/{arr_id}")
async def remove(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    """The rights are checked in start_remove; the page has already asked "wirklich?"."""
    files = str((await c.form()).get("dateien") or "") == "1"
    flow = await c.tools.start_remove(c.uid, kind, arr_id)
    values = [v for _, v in flow.step.buttons]
    out = await c.tools.choose(flow.id, "files" if files and "files" in values else "keep")
    c.hub.db.drop_events(f"{'radarr' if kind == 'movie' else 'sonarr'}:{arr_id}")
    c.view.forget()
    if out is None or out.step is None or out.step.text.lstrip().startswith(("❌", "⚠")):
        return c.note(out.step.text if out and out.step else "Das hat nicht geklappt.", False)
    return c.go("/bibliothek")


@router.post("/freigabe/{pid}")
async def approve(pid: str, c: Ctx = Depends(admin)) -> Response:
    with logged(c, "Freigabe"):
        p, text = await c.tools.decide(pid, (await c.form()).get("ja") == "1")
    c.view.forget()
    return c.note(text, p is not None and "❌" not in text, refresh="neu")


# ---- library ---------------------------------------------------------------------------------------------------------------
@router.get("/bibliothek")
async def library(c: Ctx = Depends(ctx), art: str = "", stand: str = "", suche: str = "", seite: int = 1) -> Response:
    items: list[tuple[str, Any]] = []
    if art != "buch":
        items += [(t.title, t) for t in await c.view.tiles() if (not art or t.kind == {"film": "movie", "serie": "series"}.get(art))
                  and (not suche or suche.lower() in t.title.lower())
                  and (not stand or t.complete == (stand == "da")) and (t.have or t.monitored or stand != "fehlt")]
    if art in ("", "buch"):
        items += [(b.get("title") or "?", b) for b in await c.view.books() if (book_there(b) or wanted_book(b))
                  and (not suche or suche.lower() in f"{b.get('title')} {author(b)}".lower()) and (not stand or (stand == "da") == book_there(b))]
    if art == "":
        items.sort(key=lambda x: c.view.sort_key(x[0]))
    per = 60
    pages = max(1, (len(items) + per - 1) // per)
    seite = max(1, min(seite, pages))
    images = {(k, m["id"]): m for k, src in (("movie", await c.view.movies()), ("series", await c.view.series())) for m in src} if art != "buch" else {}
    data = {"items": [x for _, x in items[(seite - 1) * per:seite * per]], "total": len(items), "art": art,
            "stand": stand, "suche": suche, "seite": seite, "pages": pages, "images": images, "has_books": c.tools.chaptarr is not None,
            "author": author, "book_there": book_there,
            "findings": sum(abgleich.lines(c)[1].values()) if c.admin and not c.hx else 0, "errors": list(c.view.errors.values())}
    if c.hx and c.request.headers.get("hx-target") == "liste":
        return c.html("bibliothek_teil.html", **data)
    return c.page("bibliothek.html", "bibliothek", "Bibliothek", **data)


def author(b: dict) -> str:
    return (b.get("author") or {}).get("authorName") or b.get("authorTitle") or ""


book_there = has_file


@router.get("/bild/{kind}/{arr_id}")
async def image(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    """The poster of a title: Radarr's/Sonarr's copy, else where they got it from, else TMDB."""
    if kind not in ("movie", "series", "book") or (kind == "book" and c.tools.chaptarr is None):
        raise HTTPException(404, "Dieses Bild gibt es nicht.")
    keep = {"Cache-Control": "private, max-age=86400"}
    if kind == "book":
        got = await c.tools.chaptarr.cover(next((b for b in await c.view.books() if b.get("id") == arr_id), {}))
        return Response(got[0], media_type=got[1], headers=keep) if got else Response(status_code=404, headers={"Cache-Control": "private, max-age=3600"})
    svc = c.tools._svc(kind)
    if got := await svc.poster(arr_id):
        return Response(got[0], media_type=got[1], headers=keep)
    item = next((x for x in await (c.view.movies() if kind == "movie" else c.view.series()) if x["id"] == arr_id), {})
    url = remote_poster(item)
    if not url and c.hub.tmdb and item.get("tmdbId"):
        try:
            path = (await c.hub.tmdb._get(f"/{'movie' if kind == 'movie' else 'tv'}/{item['tmdbId']}")).get("poster_path")
            url = f"https://image.tmdb.org/t/p/w342{path}" if path else ""
        except TmdbError:
            url = ""
    if not url:
        return Response(status_code=404, headers={"Cache-Control": "private, max-age=3600"})
    return RedirectResponse(url, 302, headers=keep)


# ---- one title ----------------------------------------------------------------------------------------------------------------
def sound(file: dict | None) -> str:
    """Languages of a file, short: "Deutsch, Englisch"."""
    return german.langs_de(german.file_langs(file)) if file else ""


@router.get("/titel/{kind}/{arr_id}")
async def title(kind: str, arr_id: int, c: Ctx = Depends(ctx), staffel: int = 0) -> Response:
    if kind not in ("movie", "series"):
        raise HTTPException(404, "Diese Seite gibt es nicht.")
    svc = c.tools._svc(kind)
    item = await svc.get(arr_id)
    key, owners = f"{'radarr' if kind == 'movie' else 'sonarr'}:{arr_id}", c.view.owners(kind, item)
    wish: Wish | None = next((w for w in await c.view.wishes() if w.key == key), None)
    episodes: list[dict] = []
    seasons = [s for s in item.get("seasons") or [] if s.get("seasonNumber", 0) > 0]
    if kind == "series" and seasons:
        have = {s["seasonNumber"]: s.get("statistics") or {} for s in seasons}
        if staffel not in have:  # the first one with something missing, else the newest
            staffel = next((n for n, st in have.items() if (st.get("episodeCount") or 0) > (st.get("episodeFileCount") or 0)), max(have))
        episodes = [episode(e) for e in await svc.episodes(arr_id, staffel)]
    names_ = await c.tools._german_titles(kind, [item.get("tmdbId")]) if c.hub.tmdb else {}
    file = item.get("movieFile") if kind == "movie" else None
    data = {"kind": kind, "item": item, "key": key, "wish": wish, "owners": names(c, owners), "mine": may_touch(c, owners),
            "seasons": seasons, "staffel": staffel, "episodes": episodes, "file": file, "sound": sound, "resolution": resolution(item),
            "profile": await c.view.profile_of(kind, item), "events": c.hub.db.events(key)[:15], "ago": c.view.ago, "when": c.view.when,
            "german_name": next(iter(names_.values()), "") if names_ else "", "states": STATES, "day": movie_day(item) if kind == "movie" else None,
            "paused": key in c.hub.store.state.paused, "long": c.view.long,
            "may_delete": c.admin or c.may("delete") or (c.may("delete_own") and c.uid in owners),
            "may_pause": c.admin or (c.may("pause") and c.uid in owners), "extra": abgleich.for_title(c, kind, item),
            "links": links.of_title(c, kind, item), "may_repair": c.tools.may(c.uid, "german_fix"), "ext": item.get("tmdbId" if kind == "movie" else "tvdbId"),
            "watched": any(w["kind"] == kind and w["ext_id"] == item.get("tmdbId" if kind == "movie" else "tvdbId") for w in c.hub.profile_db.watches(c.uid))}
    return c.page("titel.html", "bibliothek", str(item.get("title") or "Titel"), **data)


@router.get("/titel/{kind}/{arr_id}/in/{server}")
async def on_server(kind: str, arr_id: int, server: str, c: Ctx = Depends(ctx)) -> Response:
    """To this title in Plex or Jellyfin; looked up only when somebody wants to go there."""
    if kind not in ("movie", "series") or server not in ("plex", "jellyfin"):
        raise HTTPException(404, "Diese Seite gibt es nicht.")
    url = await links.on_server(c, kind, await c.tools._svc(kind).get(arr_id), server)
    if not url:
        raise HTTPException(404, f"{server.title()} zeigt diesen Titel noch nicht.")
    return RedirectResponse(url, 302)


@router.post("/titel/{kind}/{arr_id}/ton")
async def german_sound(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    """Is the audio German, and swap or delete what is not. Every change is asked first."""
    f = await c.form()
    item = await c.tools._svc(kind).get(arr_id)
    ext, season = item.get("tmdbId" if kind == "movie" else "tvdbId"), str(f.get("staffel") or "")
    what = str(f.get("was") or "")
    if what == "folgen" and kind == "series":
        call = ToolCall("w", "clean_episodes", {"tvdb_id": ext, "which": "not_german", **({"season": int(season)} if season.isdigit() else {})})
    elif what == "bescheid":
        call = ToolCall("w", "notify_german", {"kind": kind, "id": ext, "stop": f.get("aus") == "1"})
    elif what == "info":
        call = ToolCall("w", "german_info", {"kind": kind, "id": ext})
    else:
        call = ToolCall("w", "german_fix", {"tmdb_id": ext} if kind == "movie" else {"tvdb_id": ext, **({"season": int(season)} if season.isdigit() else {})})
    c.tools.take_outbox(c.uid)
    r = await c.tools.run(call, c.uid)
    if r.is_error:
        raise ArrError(r.content)
    return await answer(c, r.final or "")


@router.post("/buch/{book_id}/datei")
async def book_file(book_id: int, c: Ctx = Depends(ctx)) -> Response:
    """A book as a file, in the format chosen for this user."""
    book = next((b for b in await c.view.books() if b.get("id") == book_id and book_there(b)), None)
    if book is None:
        raise ArrError("Dieses Buch ist noch nicht da.")
    c.tools.take_outbox(c.uid)
    text = await c.tools._book_pick(c.uid, book)
    await front.WebFront(c.hub, c.hub.accounts).outbox(c.uid, c.tools.take_outbox(c.uid))
    last = next(iter(c.hub.db.messages(c.uid, 1)), None)
    if not last or not last["files"]:
        raise ArrError(text or "Die Datei ist nicht lesbar. Näheres steht unter „Zustand“.")
    return c.go(f"/meldungen/{last['id']}/datei/0")


def episode(e: dict) -> dict:
    at, f = parse(e.get("airDateUtc")), e.get("episodeFile") or {}
    if e.get("hasFile"):
        state = ("vorhanden", "ok")
    elif at is None or at > utcnow():
        state = ("kommt noch", "off")
    else:
        state = ("fehlt", "warn") if e.get("monitored") else ("nicht gewünscht", "off")
    return {"id": e["id"], "nr": e.get("episodeNumber"), "season": e.get("seasonNumber"), "title": e.get("title") or "", "at": at,
            "state": state, "res": int((((f.get("quality") or {}).get("quality") or {}).get("resolution")) or 0), "sound": sound(f), "size": f.get("size") or 0,
            "missing": state[0] == "fehlt"}


@router.post("/titel/{kind}/{arr_id}/versionen")
async def versions(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    """The indexers' versions with the reason why Radarr/Sonarr did not take them (one search on every indexer)."""
    svc, item, _ = await owned(c, kind, arr_id)
    form = await c.form()
    ep, season = str(form.get("folge") or ""), str(form.get("staffel") or "")
    params: dict[str, int] = {"movieId": arr_id}
    where = ""
    if kind == "series":
        if ep.isdigit():
            if int(ep) not in {e["id"] for e in await svc.episodes(arr_id)}:
                raise HTTPException(404, "Diese Folge gehört nicht zu dieser Serie.")
            params, where = {"episodeId": int(ep)}, f"f{ep}"
        else:
            params, where = {"seriesId": arr_id, "seasonNumber": int(season or 1)}, f"s{int(season or 1)}"
    rel = await c.view.cached(f"rel:{kind}:{arr_id}:{where}", lambda: svc.releases(**params), 300)
    c.view.show(f"{c.uid}:{kind}:{arr_id}:{where}", rel)
    cap = c.tools.max_quality(c.uid)
    rows = [{"guid": r.get("guid"), "title": r.get("title"), "size": r.get("size") or 0, "age": r.get("age"), "indexer": r.get("indexer"),
             "res": langpick._res(r), "sound": german.langs_de(german._langs(r)), "why": why_not(r), "ok": not r.get("rejections"),
             "blocked": bool(cap and langpick._res(r) > cap)} for r in rel]
    rows.sort(key=lambda r: (not r["ok"], -r["res"], -(r["size"] or 0)))
    return c.html("versionen.html", rows=rows[:40], total=len(rows), kind=kind, arr_id=arr_id, where=where)


WHY = (("language", "falsche Sprache"), ("not wanted in profile", "Auflösung passt nicht zum Profil"), ("sample", "nur ein Ausschnitt"),
       ("blocklist", "schon einmal beschädigt, gesperrt"), ("blacklist", "schon einmal beschädigt, gesperrt"), ("larger than", "zu groß"),
       ("smaller than", "zu klein"), ("retention", "zu alt"), ("custom format", "Ton oder Format passt nicht zum Profil"),
       ("already", "liegt schon in gleicher Qualität vor"), ("not an upgrade", "keine bessere Fassung"), ("cutoff", "Qualität ist schon erreicht"),
       ("unknown", "Titel nicht sicher erkannt"), ("wrong", "ein anderer Titel"), ("minimum age", "noch zu neu"), ("free space", "zu wenig Speicherplatz"))


def why_not(r: dict) -> str:
    out = []
    for x in r.get("rejections") or []:
        text = str(x.get("reason") if isinstance(x, dict) else x)
        out.append(next((de for en, de in WHY if en in text.lower()), text[:80]))
    return ", ".join(dict.fromkeys(out))


@router.post("/titel/{kind}/{arr_id}/laden")
async def grab(kind: str, arr_id: int, c: Ctx = Depends(ctx)) -> Response:
    """Load one of the versions just shown, whatever the profile says – but never above the user's own quality."""
    svc, item, _ = await owned(c, kind, arr_id)
    form = await c.form()
    guid, where = str(form.get("guid") or ""), str(form.get("wo") or "")
    rel = next((r for r in c.view.shown.get(f"{c.uid}:{kind}:{arr_id}:{where}", []) if r.get("guid") == guid), None)
    if rel is None:
        raise ArrError("Die Liste ist zu alt. Bitte noch einmal suchen.")
    cap = c.tools.max_quality(c.uid)
    if cap and langpick._res(rel) > cap:
        raise ArrError(f"{res_label(langpick._res(rel))} ist für dich gesperrt.")
    await svc.grab(rel)
    key = f"{'radarr' if kind == 'movie' else 'sonarr'}:{arr_id}"
    if key not in c.hub.store.state.tracked:
        c.hub.store.track(key.split(":")[0], arr_id, item["title"], c.uid)
    c.hub.db.event(key, f"Von Hand gewählt: {rel.get('title')}")
    c.view.forget()
    return c.note("Der Download startet gleich.", refresh="neu")


# ---- downloads --------------------------------------------------------------------------------------------------------------------
@router.get("/downloads")
async def loads(c: Ctx = Depends(ctx)) -> Response:
    return c.page("downloads.html", "downloads", "Downloads", **await loads_data(c))


@router.get("/teil/downloads")
async def loads_part(c: Ctx = Depends(ctx)) -> Response:
    return c.html("downloads_teil.html", **await loads_data(c))


async def loads_data(c: Ctx) -> dict:
    snap = await c.view.downloads()
    items = [i for i in snap.items if c.admin or c.uid in i.owners]
    active = [i for i in items if i.state in (downloads.DOWNLOADING, downloads.IMPORTING)]
    waiting = [i for i in items if i.state in (downloads.QUEUED, downloads.PAUSED)]
    left = sum(i.mb_left for i in snap.items) * 2**20
    eta = ""
    sab = c.hub.sab
    queue = None
    if sab is not None:
        try:
            queue = await c.view.cached("sab", sab.queue, 3)
        except SabError:
            queue = None
    if queue and not queue.paused and queue.speed_kbps > 1 and left:
        eta = f"{datetime.now(c.hub.tz) + timedelta(seconds=left / 1024 / queue.speed_kbps):%H:%M}"
    done = [f for f in reversed(c.hub.store.state.finished) if c.admin or c.uid in f["chat_ids"]][:15]
    return {"active": active, "waiting": waiting, "stuck": [i for i in items if i.state == downloads.PROBLEM], "done": done, "queue": queue,
            "left": left, "eta": eta, "snap": snap, "ago": c.view.ago, "names": lambda o: names(c, o), "problem": downloads.explain, "links": lambda i: links.base(c, i.key.split(":")[0]) if c.admin else "",
            "seen": c.hub.arrival.result, "limit": speed((queue.limit_kbps if queue else 0) / 1024)}


def speed(mb: float) -> str:
    """12.0 -> "12", 2.5 -> "2,5", 0 -> ""."""
    return f"{mb:.1f}".removesuffix(".0").replace(".", ",") if mb else ""


@router.post("/downloads/pause")
async def sab_pause(c: Ctx = Depends(admin)) -> Response:
    sab = need_sab(c)
    on = (await c.form()).get("an") == "1"
    await sab.pause(on)
    c.view.forget()
    return c.note("Alle Downloads sind angehalten." if on else "Die Downloads laufen weiter.", refresh="neu")


@router.post("/downloads/tempo")
async def sab_speed(c: Ctx = Depends(admin)) -> Response:
    raw = str((await c.form()).get("mb") or "0").strip().lower().removesuffix("mb/s").strip().replace(",", ".")
    if not re.fullmatch(r"\d{1,5}(\.\d{1,3})?", raw) or 0 < float(raw) < 0.1:
        raise ArrError("Bitte eine Zahl in MB/s eintragen, zum Beispiel 12 oder 2,5. Leer oder 0 heißt ohne Limit.")
    mb = float(raw)
    await need_sab(c).limit(mb)
    c.view.forget()
    return c.note(f"Tempolimit: {speed(mb)} MB/s." if mb else "Kein Tempolimit mehr.", refresh="neu")


@router.post("/downloads/{nzo}/zuerst")
async def sab_first(nzo: str, c: Ctx = Depends(admin)) -> Response:
    await need_sab(c).first(known_job(await c.view.downloads(), nzo))
    c.view.forget()
    return c.note("Lädt als Nächstes.", refresh="neu")


@router.post("/downloads/{nzo}/andere")
async def other_version(nzo: str, c: Ctx = Depends(ctx)) -> Response:
    """Throw this download away, never take it again and search another version."""
    snap = await c.view.downloads()
    known_job(snap, nzo)
    it = next(i for i in snap.items if i.nzo == nzo)
    if not may_touch(c, it.owners):
        raise HTTPException(403, "Das ist nicht dein Titel.")
    app, _, raw = it.key.partition(":")
    svc = {"radarr": c.hub.radarr, "sonarr": c.hub.sonarr, "chaptarr": c.tools.chaptarr}.get(app)
    if svc is None:
        raise ArrError("Das geht hier nicht.")
    recs = [q for q in await svc.queue() if q.get("downloadId") == nzo]
    if not recs:
        raise ArrError("Der Download ist schon weg.")
    with logged(c, f"{it.title}: andere Version"):
        await autopilot.drop(svc, recs)
        if app == "radarr":
            await svc.search(int(raw))
        elif app == "chaptarr":
            await svc.want(int(raw))
        else:
            await svc.search_episodes([q["episodeId"] for q in recs if q.get("episodeId")])
    c.hub.db.event(it.key, "Version verworfen, andere wird gesucht")
    c.view.forget()
    return c.note(f"{it.title}: Diese Version kommt nicht wieder, eine andere wird gesucht.", refresh="neu")


@router.post("/downloads/{nzo}/uebernehmen")
async def take_over(nzo: str, c: Ctx = Depends(ctx)) -> Response:
    """It is loaded, only the name was not recognised: import it for the title it was loaded for."""
    snap = await c.view.downloads()
    known_job(snap, nzo)
    it = next(i for i in snap.items if i.nzo == nzo)
    if not may_touch(c, it.owners):
        raise HTTPException(403, "Das ist nicht dein Titel.")
    svc = {"radarr": c.hub.radarr, "sonarr": c.hub.sonarr}.get(it.key.split(":")[0], c.tools.chaptarr)
    recs = [q for q in await svc.queue() if q.get("downloadId") == nzo]
    if not recs:
        raise ArrError("Der Download ist schon weg.")
    if not await autopilot.Autopilot.manual_import(svc, nzo, recs):
        raise ArrError(f"{svc.kind} findet darin keine Datei, die eindeutig zu diesem Titel gehört. Bitte dort von Hand zuordnen oder eine andere Version laden.")
    c.hub.db.event(it.key, "Fertigen Download von Hand übernommen")
    c.view.forget()
    return c.note(f"{svc.kind} übernimmt „{it.title}“. Steht der Titel in einer Minute noch hier, hilft „Andere Version laden“.", refresh="neu")


def need_sab(c: Ctx) -> Any:
    if c.hub.sab is None:
        raise ArrError("SABnzbd ist nicht eingerichtet.")
    return c.hub.sab


def known_job(snap: downloads.Snapshot, nzo: str) -> str:
    if not any(i.nzo == nzo for i in snap.items):
        raise ArrError("Diesen Download gibt es nicht mehr.")
    return nzo


# ---- calendar ------------------------------------------------------------------------------------------------------------------------
@router.get("/kalender")
async def calendar(c: Ctx = Depends(ctx), alle: str = "") -> Response:
    today = datetime.now(c.hub.tz).date()
    only = None
    if not c.admin and alle != "1":
        only = {("movie" if r["kind"] == "movie" else "series", r.get("tmdb") if r["kind"] == "movie" else r.get("tvdb"))
                for r in c.hub.store.state.requests if r["chat_id"] == c.uid}
    days = [today + timedelta(days=i) for i in range(14)]
    cells: dict[date, list[dict]] = {d: [] for d in days}
    for e in await c.view.cached(f"cal:{today}:{sorted(only) if only else ''}", lambda: entries(c, today, days[-1], only), 300):
        cells[e["day"]].append(e)
    later = [w for w in await c.view.wishes(None if c.admin or alle == "1" else c.uid) if w.state == UPCOMING and (w.day is None or w.day > days[-1])]
    return c.page("kalender.html", "kalender", "Kalender", days=days, cells=cells, today=today, later=later, long=c.view.long, alle=alle)


async def entries(c: Ctx, start: date, end: date, only: set | None) -> list[dict]:
    out = []
    try:
        for ep in await c.hub.sonarr.calendar(start, end + timedelta(days=1)) if c.hub.sonarr else []:
            s, at = ep.get("series") or {}, parse(ep.get("airDateUtc"))
            if at and (only is None or ("series", s.get("tvdbId")) in only) and start <= (d := at.astimezone(c.hub.tz).date()) <= end:
                out.append({"day": d, "title": s.get("title") or "?", "sub": f"Staffel {ep.get('seasonNumber')}, Folge {ep.get('episodeNumber')}",
                            "have": bool(ep.get("hasFile")), "url": f"/titel/series/{s.get('id') or ep.get('seriesId')}", "at": at})
        for m in await c.hub.radarr.calendar(start, end + timedelta(days=1)) if c.hub.radarr else []:
            if only is not None and ("movie", m.get("tmdbId")) not in only:
                continue
            for name, what in (("inCinemas", "im Kino"), ("digitalRelease", "digital"), ("physicalRelease", "auf Disc")):
                at = parse(m.get(name))
                if at and start <= at.date() <= end:
                    out.append({"day": at.date(), "title": m.get("title") or "?", "sub": f"Film, {what}", "have": bool(m.get("hasFile")),
                                "url": f"/titel/movie/{m.get('id')}", "at": at})
        for b in await c.view.books() if only is None else ():
            at = parse(b.get("releaseDate"))
            if at and start <= at.date() <= end and (wanted_book(b) or book_there(b)):
                out.append({"day": at.date(), "title": b.get("title") or "?", "sub": f"Buch, {author(b)}", "have": book_there(b), "url": "/bibliothek?art=buch", "at": at})
    except ArrError as e:
        log.info("Kalender: %s", e)
        c.view.errors["Kalender"] = "Der Kalender ist gerade unvollständig."
    return sorted(out, key=lambda e: (e["at"], e["title"]))

