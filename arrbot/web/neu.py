""""Neuer Wunsch": one search field. What was typed (understand.py) decides which fields appear; the server checks every
choice again (quality, limits) before anything is added."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from ..ai import understand
from ..ai.llm import LLMError
from ..ai.tooltypes import Flow, Offer, View, _movie_cand, _series_cand
from ..ai.understand import BOOK, COLLECTION, IDEA, MOVIE, SERIES, Ask
from ..core import books, profilepick
from ..core.overview import res_label
from ..core.state import utcnow
from ..sources.arr import ArrError
from ..sources.tmdb import TmdbError
from . import front
from .account import quota
from .pages import logged
from .server import Ctx, ctx

log = logging.getLogger(__name__)
router = APIRouter()

MAX_TEXT = 200
RESOLUTIONS, FLOORS = profilepick.BEST, profilepick.FLOORS
# GB per minute when the library says nothing yet
GB_PER_MIN = {720: 0.03, 1080: 0.075, 2160: 0.22}
KINDS = {MOVIE: "Film", SERIES: "Serie", COLLECTION: "Filmreihe", BOOK: "Buch"}
MOOD_CHOICES = ("lustig", "spannend", "gruselig", "romantisch", "nachdenklich", "action", "krimi", "science fiction", "fantasy", "familie", "doku")


# ---- page and search ------------------------------------------------------------------------------------------------
@router.get("/neu")
async def page(c: Ctx = Depends(ctx), q: str = "") -> Response:
    return c.page("neu.html", "wuensche", "Neuer Wunsch", q=q[:MAX_TEXT], quota=quota(c, c.uid), has_books=c.tools.chaptarr is not None,
                  has_ai=c.hub.has_ai)


@router.post("/neu/suche")
async def search(c: Ctx = Depends(ctx)) -> Response:
    text = " ".join(str((await c.form()).get("q") or "").split())[:MAX_TEXT]
    if not text:
        return c.html("neu_leer.html", text="Gib einen Titel ein oder beschreibe, was du sehen möchtest.", asked="")
    ask = understand.rules(text)
    out = await answer(c, ask)
    if out is not None:
        return out
    better, why = await ask_ai(c, text, ask)
    if better is not None:
        out = await answer(c, better, guessed=True)
        if out is not None:
            return out
    return c.html("neu_leer.html", asked=text, text=why or f"Zu „{ask.title or text}“ finde ich nichts. Schreib den Titel anders "
                  "oder beschreibe, worum es geht.")


async def ask_ai(c: Ctx, text: str, before: Ask) -> tuple[Ask | None, str]:
    """(what the AI understood, reason if it was not asked). Counted like every other question of the user."""
    if not c.hub.has_ai:
        return None, ""
    if refused := await c.hub.refuse(c.uid, text):
        return None, front.plain(refused.text) or "Du bist gerade gesperrt."
    try:
        turn = await c.hub.think(c.uid, understand.SYSTEM, text)
    except LLMError as e:
        log.info("KI für die Suche: %s", e)
        return None, ""
    return understand.read(turn.text or "", before), ""


async def answer(c: Ctx, a: Ask, guessed: bool = False) -> Response | None:
    """The fields for what was understood, None if nothing was found."""
    if a.kind == IDEA:
        return await ideas_form(c, a)
    if a.kind == BOOK:
        return await book_hits(c, a)
    if a.kind == COLLECTION:
        out = await collection_form(c, a)
        if out is not None:
            return out
        a.kind = MOVIE
    hits = await find(c, a)
    if not hits:
        return None
    best = exact(c, a, hits)
    if best is not None:
        return await card(c, best, a, others=[h for h in hits if h is not best][:4])
    if len(hits) == 1 and (guessed or fits(c, a.title, hits[0])):
        return await card(c, hits[0], a, others=[])
    if not guessed and c.hub.has_ai and not any(fits(c, a.title, h) for h in hits):
        return None  # nothing sounds like it: the AI may know what was meant
    return c.html("neu_auswahl.html", hits=hits[:8], ask=a, kinds=KINDS)


# ---- movies and series --------------------------------------------------------------------------------------------------
@dataclass
class Hit:
    kind: str
    ext_id: int
    title: str
    year: int | None
    item: dict
    lib_id: int | None = None

    @property
    def text(self) -> str:
        return str(self.item.get("overview") or "")


def norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


def fits(c: Ctx, query: str, h: Hit) -> bool:
    return c.tools._names_fit(query, h.item) or norm(query) in norm(h.title)


def exact(c: Ctx, a: Ask, hits: list[Hit]) -> Hit | None:
    """The one hit that is called exactly like what was typed."""
    want = norm(a.title)
    same = [h for h in hits if want in {norm(h.title), *(norm(str(n)) for n in (h.item.get("title"), h.item.get("originalTitle")) if n)}]
    if a.year:
        same = [h for h in same if h.year and abs(h.year - a.year) <= 1]
    if a.kind:
        same = [h for h in same if h.kind == a.kind] or same
    return same[0] if len(same) == 1 else None


async def find(c: Ctx, a: Ask) -> list[Hit]:
    out: list[Hit] = []
    failed: ArrError | None = None
    for kind in (MOVIE, SERIES):
        if a.kind in (MOVIE, SERIES) and kind != a.kind or (c.hub.radarr if kind == MOVIE else c.hub.sonarr) is None:
            continue
        try:
            items = await c.tools._lookup(kind, a.title, a.year)
        except ArrError as e:
            failed = e
            continue
        items = [m for m in items if m.get("tmdbId" if kind == MOVIE else "tvdbId")][:10]
        out += [make(kind, m, {}) for m in items]
    if not out and failed:
        raise failed
    try:
        names = {k: await c.tools._german_titles(k, [h.item.get("tmdbId") for h in out if h.kind == k][:8]) for k in (MOVIE, SERIES)}
        for h in out:
            h.title = names[h.kind].get(h.item.get("tmdbId") or 0) or h.title
    except (TmdbError, ArrError) as e:
        log.info("Deutsche Titel: %s", e)
    good = [h for h in out if fits(c, a.title, h)]
    return good or out[:6]


def make(kind: str, m: dict, names: dict) -> Hit:
    return Hit(kind, int(m["tmdbId"] if kind == MOVIE else m["tvdbId"]), names.get(m.get("tmdbId")) or m.get("title") or "?", m.get("year") or None, m,
               m.get("id") or None)


async def load(c: Ctx, kind: str, ext_id: int) -> Hit:
    """One title fresh from Radarr/Sonarr (never trusts what the browser sent)."""
    if kind not in (MOVIE, SERIES):
        raise HTTPException(404, "Diese Art gibt es nicht.")
    svc = c.tools._svc(kind)
    m = await c.view.cached(f"look:{kind}:{ext_id}", lambda: svc.lookup_tmdb(ext_id) if kind == MOVIE else svc.lookup_tvdb(ext_id), 300)
    names: dict = {}
    if c.hub.tmdb and m.get("tmdbId"):
        try:
            names = await c.tools._german_titles(kind, [m["tmdbId"]])
        except (TmdbError, ArrError) as e:
            log.info("Deutscher Titel: %s", e)
    return make(kind, m, names)


@router.get("/neu/karte/{kind}/{ext_id}")
async def show_card(kind: str, ext_id: int, c: Ctx = Depends(ctx), res: int = 0, ab: int = 0, ton: str = "", staffeln: str = "") -> Response:
    a = Ask("", kind, res=res, floor=ab, sound=ton, seasons=[int(x) for x in staffeln.split(",") if x.isdigit()][:60])
    out = await card(c, await load(c, kind, ext_id), a, [])
    return out if c.hx else c.page("neu_seite.html", "wuensche", "Neuer Wunsch", inner=out.body.decode(), quota=quota(c, c.uid))


@dataclass
class Season:
    n: int
    episodes: int = 0  # 0 = not known
    have: int = 0
    want: int = 0

    @property
    def there(self) -> bool:
        return self.have > 0 and self.have >= self.want

    @property
    def text(self) -> str:
        if self.there:
            return "schon da"
        if self.have:
            return f"{self.have} von {self.want} da"
        return f"{self.episodes} Folgen" if self.episodes else ""


async def seasons_of(c: Ctx, h: Hit) -> list[Season]:
    out = []
    item = await c.hub.sonarr.get(h.lib_id) if h.lib_id else h.item
    per = await episodes_per_season(c, h)
    for s in item.get("seasons") or []:
        n = s.get("seasonNumber", 0)
        if n > 0:
            st = s.get("statistics") or {} if h.lib_id else {}
            out.append(Season(n, per.get(n) or st.get("totalEpisodeCount") or 0, st.get("episodeFileCount") or 0,
                              max(st.get("episodeCount") or 0, 0 if st.get("episodeFileCount") else 1)))
    return sorted(out, key=lambda s: s.n)


async def episodes_per_season(c: Ctx, h: Hit) -> dict[int, int]:
    tmdb_id = h.item.get("tmdbId")
    if not c.hub.tmdb or not tmdb_id:
        return {}
    try:
        return await c.view.cached(f"eps:{tmdb_id}", lambda: c.hub.tmdb.season_episodes(int(tmdb_id)), 3600)
    except (TmdbError, ArrError):
        return {}


async def card(c: Ctx, h: Hit, a: Ask, others: list[Hit]) -> Response:
    """The result with its fields, filled with what was already said in the search field."""
    res, sound = await profilepick.default(c.tools, h.kind, c.uid)
    cap = c.tools.max_quality(c.uid)
    res, low = levels(c, a, res, cap)
    if a.sound:
        sound = a.sound
    seasons = await seasons_of(c, h) if h.kind == SERIES else []
    known = {s.n for s in seasons}
    chosen = [n for n in a.seasons if n in known]
    if not chosen and h.lib_id:
        chosen = [s.n for s in seasons if not s.there]
    sounds = dict(profilepick.SOUNDS)
    if sound == profilepick.ANY:
        sounds = {profilepick.ANY: "wie im Standardprofil", **sounds}
    pick = Pick(h, res=res, sound=sound, floor=low, scope="some" if chosen else "all", seasons=chosen)
    return c.html("neu_karte.html", h=h, seasons=seasons, pick=pick, sounds=sounds, resolutions=RESOLUTIONS, floors=FLOORS, cap=cap, others=others, quota=quota(c, c.uid),
                  too_high=bool(a.res and cap and a.res > cap), kinds=KINDS, s=await summary(c, pick, seasons),
                  only=None if h.lib_id else c.hub.compare.row(f"{h.kind}:{h.ext_id}"), servers=" und ".join(c.hub.servers.names))


@dataclass
class Pick:
    h: Hit
    res: int
    sound: str
    scope: str = "all"  # all | some | future
    seasons: list[int] = field(default_factory=list)
    floor: int = 480  # at least this


def levels(c: Ctx, a: Ask, res: int, cap: int) -> tuple[int, int]:
    """(at best, at least): what was typed, else the standard and what this person chose last time."""
    want = a.res or max(a.floor, res)
    if want in RESOLUTIONS and (not cap or want <= cap):
        res = want
    return res, min(a.floor or usual_floor(c), res)


def usual_floor(c: Ctx) -> int:
    got = c.hub.db.get(f"floor:{c.uid}")
    return got if got in FLOORS else FLOORS[0]


def read_floor(c: Ctx, f: Any, res: int) -> int:
    raw = str(f.get("ab") or "")
    return min(int(raw) if raw.isdigit() and int(raw) in FLOORS else usual_floor(c), res) or FLOORS[0]


async def read_pick(c: Ctx) -> tuple[Pick, list[Season]]:
    f = await c.form()
    try:
        kind, ext_id, res = str(f["kind"]), int(str(f["id"])), int(str(f.get("res") or 0))
    except (KeyError, ValueError):
        raise HTTPException(400, "Diese Angabe passt nicht.") from None
    h = await load(c, kind, ext_id)
    seasons = await seasons_of(c, h) if kind == SERIES else []
    known = {s.n for s in seasons}
    chosen = sorted({int(x) for x in f.getlist("staffel") if str(x).isdigit()} & known)
    scope = str(f.get("umfang") or "all")
    if h.lib_id and kind == SERIES:
        scope = "some"
    return Pick(h, res, str(f.get("ton") or ""), scope if scope in ("all", "some", "future") else "all", chosen,
                read_floor(c, f, res)), seasons


@dataclass
class Summary:
    scope: str = ""
    size: str = ""
    quality: str = ""
    profile: str = ""
    creates: bool = False
    over: str = ""  # reason: limit
    first: list[int] = field(default_factory=list)  # as many seasons as still fit
    error: str = ""
    there: str = ""  # nothing to do: it is there already
    held: bool = False  # an admin has to say yes

    @property
    def ok(self) -> bool:
        return not (self.over or self.error or self.there)


async def summary(c: Ctx, p: Pick, seasons: list[Season]) -> Summary:
    """What pressing "Wünschen" would do now."""
    s, h = Summary(), p.h
    wanted: list[Season] = []
    if h.kind == SERIES:
        wanted = [x for x in seasons if p.scope == "all" or (p.scope == "some" and x.n in p.seasons)]
        s.scope = scope_text(p, seasons)
        if p.scope == "some" and not wanted:
            s.error = "Wähle mindestens eine Staffel aus." if any(not x.there for x in seasons) else ""
            if not s.error:
                s.there = "Alle erschienenen Staffeln sind schon da. Neue Folgen kommen von allein."
            return s
        if wanted and all(x.there for x in wanted):
            s.there = "Diese Staffeln sind schon da."
            return s
    elif h.item.get("hasFile"):
        s.there = "Diesen Film gibt es schon."
        return s
    if h.lib_id:
        prof = await c.view.profile_of(h.kind, await c.tools._svc(h.kind).get(h.lib_id))
        res = c.view.max_res(prof)
        s.quality, s.profile = (f"bis {'4K' if res == 2160 else f'{res}p'}" if res else ""), f"„{prof.get('name')}“" if prof else ""
        cap = c.tools.max_quality(c.uid)
        if cap and res > cap:
            s.error = "Dieser Titel wird in einer Qualität geladen, die für dich gesperrt ist. Frag den Admin."
            return s
    else:
        try:
            choice = await profilepick.choose(c.tools, h.kind, c.uid, p.res, p.sound, p.floor)
        except ArrError as e:
            s.error = str(e)
            return s
        res = p.res
        s.quality = f"nur {res_label(res)}" if p.floor == res else f"am liebsten {res_label(res)}, mindestens {res_label(p.floor)}"
        s.profile, s.creates = f"„{choice.name}“", choice.wish is not None
    counts = await counts_for(c, p, wanted)
    s.over = front.plain(c.users.title_limit(c.uid, **counts) or "") if c.users else ""
    if s.over and h.kind == SERIES and len(wanted) > 1:
        nums = [x.n for x in wanted if not x.there]
        for n in range(len(nums) - 1, 0, -1):
            some = Pick(h, p.res, p.sound, "some", nums[:n], p.floor)
            if not c.users.title_limit(c.uid, **await counts_for(c, some, [x for x in wanted if x.n in some.seasons])):
                s.first = some.seasons
                break
    s.size = await size_text(c, h, res, wanted)
    if not c.admin and c.hub.approvals.applies(c.uid, h.kind):
        s.held = await c.tools._hold_rule(Flow("", c.uid, cand(h))) is not None
    return s


def scope_text(p: Pick, seasons: list[Season]) -> str:
    if p.scope == "future":
        return "nur neue Folgen"
    if p.scope == "all":
        return f"alle {len(seasons)} Staffeln" if len(seasons) > 1 else "ganze Serie"
    n = p.seasons
    if len(n) > 2 and n == list(range(n[0], n[-1] + 1)):
        return f"Staffel {n[0]} bis {n[-1]}"
    return f"Staffel {', '.join(map(str, n))}" if n else ""


def cand(h: Hit) -> Any:
    out = _movie_cand(h.item) if h.kind == MOVIE else _series_cand(h.item)
    out.title, out.tmdb_id = h.title, h.item.get("tmdbId")
    return out


async def counts_for(c: Ctx, p: Pick, wanted: list[Season]) -> dict[str, int]:
    """The same counting as when it is added (tools._series_counts / _search_again)."""
    if p.h.kind == MOVIE:
        return {"filme": 1}
    if p.scope == "future":
        return await c.tools._series_counts(Flow("", c.uid, cand(p.h), "future", None))
    if p.h.lib_id:
        missing, _ = await c.hub.sonarr.search_missing(p.h.lib_id, [x.n for x in wanted], dry=True)
        return {"folgen": len(missing), "staffeln": len({e.get("seasonNumber") for e in missing})}
    return await c.tools._series_counts(Flow("", c.uid, cand(p.h), "all" if p.scope == "all" else None,
                                             [x.n for x in wanted] if p.scope == "some" else None))


async def size_text(c: Ctx, h: Hit, res: int, wanted: list[Season]) -> str:
    """"etwa 12 GB", from what titles of this resolution weigh in this library."""
    per_min = GB_PER_MIN.get(res, 0.075)
    known = [(m["sizeOnDisk"] / 2**30, m["runtime"]) for m in await c.view.movies()
             if m.get("sizeOnDisk") and m.get("runtime") and (((m.get("movieFile") or {}).get("quality") or {}).get("quality") or {}).get("resolution") == res]
    if len(known) >= 5:
        per_min = sum(g for g, _ in known) / sum(r for _, r in known)
    if h.kind == MOVIE:
        gb = per_min * (h.item.get("runtime") or 105)
    else:
        n = sum((x.want - x.have if x.have else x.episodes) for x in wanted)
        if not n:
            return ""
        gb = per_min * 0.7 * (h.item.get("runtime") or 45) * n  # episodes are packed tighter than movies
    return f"etwa {gb / 1024:.1f} TB".replace(".", ",") if gb >= 1024 else f"etwa {max(1, round(gb))} GB"


def keep_floor(c: Ctx, f: Any) -> None:
    """Chosen by hand: preselected next time."""
    if str(f.get("ab") or "").isdigit() and int(str(f["ab"])) in FLOORS:
        c.hub.db.set(f"floor:{c.uid}", int(str(f["ab"])))


@router.post("/neu/stand")
async def state(c: Ctx = Depends(ctx)) -> Response:
    """The summary beside the fields, after every change."""
    p, seasons = await read_pick(c)
    return c.html("neu_stand.html", s=await summary(c, p, seasons), h=p.h, quota=quota(c, c.uid))


@router.post("/neu/wuenschen")
async def wish(c: Ctx = Depends(ctx)) -> Response:
    p, seasons = await read_pick(c)
    s = await summary(c, p, seasons)
    if s.there or s.error or s.over:
        raise ArrError(s.there or s.error or s.over)
    keep_floor(c, await c.form())
    return done(c, *await add(c, p), back=str((await c.form()).get("zurueck") or ""))


async def add(c: Ctx, p: Pick) -> tuple[str, bool, str]:
    """(text, ok, page of the title). Limits, quality and approvals are checked once more inside the tools."""
    h = p.h
    with logged(c, f"Wunsch {h.title}"):
        if h.lib_id:
            text = (await c.tools._search_existing(c.uid, h.kind, h.lib_id, p.seasons if h.kind == SERIES else None)).text
            c.view.forget()
            return text, True, f"/titel/{h.kind}/{h.lib_id}"
        choice = await profilepick.choose(c.tools, h.kind, c.uid, p.res, p.sound, p.floor)
        flow = Flow(uuid.uuid4().hex[:10], c.uid, cand(h), None if p.scope == "some" else p.scope, p.seasons if p.scope == "some" else None)
        counts = {"filme": 1} if h.kind == MOVIE else await c.tools._series_counts(flow)
        await c.tools._check_title_limit(c.uid, **counts)  # before a profile is created
        flow.profile = await profilepick.ensure(c.tools, h.kind, choice)
        step = await c.tools._advance(flow)
    c.view.forget()
    added = step.text.startswith("✅")
    url = "/wuensche"
    if added:
        items = await (c.view.movies() if h.kind == MOVIE else c.view.series())
        lib = next((m for m in items if m.get("tmdbId" if h.kind == MOVIE else "tvdbId") == h.ext_id), None)
        url = f"/titel/{h.kind}/{lib['id']}" if lib else url
    return step.text, not step.text.startswith("❌"), url


def done(c: Ctx, text: str, ok: bool, url: str, back: str = "") -> Response:
    if not ok:
        return c.note(text, False)
    if back == "liste":  # suggestions: stay on the list
        return c.note(text, refresh="neu")
    return c.html("neu_fertig.html", text=text, url=url, quota=quota(c, c.uid))


# ---- film series --------------------------------------------------------------------------------------------------------------
async def collection_form(c: Ctx, a: Ask) -> Response | None:
    if c.hub.tmdb is None or c.hub.radarr is None:
        return None
    try:
        coll = await c.hub.tmdb.collection(a.title)
    except TmdbError as e:
        raise ArrError(f"TMDB: {e}") from e
    if not coll or not coll["parts"]:
        return None
    have = {m.get("tmdbId"): m for m in await c.view.movies()}
    today = utcnow().date().isoformat()
    parts = [{**x, "lib": have.get(x["id"]), "there": bool((have.get(x["id"]) or {}).get("hasFile")), "out": bool(x["date"]) and x["date"] <= today}
             for x in coll["parts"]]
    res, sound = await profilepick.default(c.tools, MOVIE, c.uid)
    cap = c.tools.max_quality(c.uid)
    res, low = levels(c, a, res, cap)
    sounds = dict(profilepick.SOUNDS)
    if sound == profilepick.ANY:
        sounds = {profilepick.ANY: "wie im Standardprofil", **sounds}
    missing = [x["id"] for x in parts if not x["there"]]
    return c.html("neu_reihe.html", name=coll["name"], parts=parts, res=res, low=low, floors=FLOORS, sound=a.sound or sound, sounds=sounds, resolutions=RESOLUTIONS, cap=cap,
                  missing=missing, over=front.plain(c.users.title_limit(c.uid, filme=len(missing)) or "") if missing else "")


@router.post("/neu/reihe")
async def collection_add(c: Ctx = Depends(ctx)) -> Response:
    f = await c.form()
    ids = [int(x) for x in f.getlist("teil") if str(x).isdigit()][:40]
    if not ids:
        raise ArrError("Wähle mindestens einen Teil aus.")
    if over := c.users.title_limit(c.uid, filme=len(ids)):
        raise ArrError(over)
    keep_floor(c, f)
    res = int(str(f.get("res") or 0)) if str(f.get("res") or "").isdigit() else 0
    lines, good = [], 0
    for i in ids:
        h = await load(c, MOVIE, i)
        if h.item.get("hasFile"):
            continue
        try:
            text, ok, _ = await add(c, Pick(h, res, str(f.get("ton") or ""), floor=read_floor(c, f, res)))
        except ArrError as e:
            text, ok = str(e), False
        good += ok
        lines.append(f"{h.title}: " + ("wird gesucht" if ok and "⏳" not in text else front.plain(text)))
    return done(c, "\n".join(lines) or "Alle Teile sind schon da.", bool(good) or not lines, "/wuensche")


# ---- books ---------------------------------------------------------------------------------------------------------------------------
async def book_hits(c: Ctx, a: Ask) -> Response | None:
    if c.tools.chaptarr is None:
        return c.html("neu_leer.html", asked=a.text, text="Für Bücher muss Chaptarr eingerichtet sein. Das geht unter Einstellungen.")
    hits: list[dict] = []
    for q in dict.fromkeys([f"{a.title} {a.author}".strip(), a.title]):
        hits = books.dedupe([h for h in await c.tools.chaptarr.lookup(q) if h.get("title")])[:6]
        if hits:
            break
    if not hits:
        return None
    c.view.show(f"books:{c.uid}", hits)
    fmt = a.fmt or (c.tools._book_fmt(c.uid) or "epub")
    return c.html("neu_buch.html", hits=hits, fmt=fmt, formats=books.NAMES, over=front.plain(c.users.title_limit(c.uid, buecher=1) or ""),
                  there=lambda b: bool((b.get("statistics") or {}).get("bookFileCount")), name=books.label)


@router.post("/neu/buch")
async def book_add(c: Ctx = Depends(ctx)) -> Response:
    f = await c.form()
    hits = c.view.shown.get(f"books:{c.uid}", [])
    raw, fmt = str(f.get("buch") or ""), str(f.get("format") or "")
    if not raw.isdigit() or int(raw) >= len(hits):
        raise ArrError("Die Liste ist zu alt. Bitte noch einmal suchen.")
    if fmt not in books.NAMES:
        fmt = "epub"
    if c.tools.book_formats is not None:
        c.tools.book_formats.set(c.uid, fmt)
    with logged(c, f"Buch {hits[int(raw)].get('title')}"):
        text = await c.tools._book_pick(c.uid, hits[int(raw)], fmt, False)
    files = [x for x in c.tools.take_outbox(c.uid) if isinstance(x, View) and x.kind == "file"]
    for x in files:
        await front.WebFront(c.hub, c.hub.accounts).files(c.uid, x.arg)
    return done(c, text, not text.startswith("⚠"), "/meldungen" if files else "/wuensche")


# ---- ideas -----------------------------------------------------------------------------------------------------------------------------
async def ideas_form(c: Ctx, a: Ask) -> Response:
    people = [u for u in c.users.listing() if u.role in ("admin", "user") and u.id != c.uid]
    return c.html("neu_idee.html", ask=a, moods=MOOD_CHOICES, people=people, **await ideas(c, a.only, a.mood, a.max_minutes, a.like, 0))


async def ideas(c: Ctx, kind: str, mood: str, minutes: int | None, like: str, with_uid: int) -> dict:
    """Suggestions that fit, without the AI: from TMDB, own taste and what is on the server."""
    c.tools.take_outbox(c.uid)
    if with_uid:
        out = await c.tools._t_suggest_together(c.uid, str(with_uid), kind or None)
    else:
        out = await c.tools._t_suggest(c.uid, kind or None, mood=mood or None, max_minutes=minutes, like=like or None)
    offer = next((x for x in c.tools.take_outbox(c.uid) if isinstance(x, Offer)), None)
    note = "" if offer else front.plain(getattr(out, "text", "")) or "Dafür braucht es einen TMDB-Schlüssel (Einstellungen)."
    if offer is not None and offer.calibrate:
        note = ""
    return {"offer": offer, "note": note}


@router.post("/neu/ideen")
async def ideas_part(c: Ctx = Depends(ctx)) -> Response:
    f = await c.form()
    kind, minutes, who = str(f.get("art") or ""), str(f.get("minuten") or ""), str(f.get("mit") or "")
    return c.html("neu_ideen_teil.html", **await ideas(
        c, kind if kind in (MOVIE, SERIES) else "", str(f.get("stimmung") or "")[:60], int(minutes) if minutes.isdigit() else None,
        str(f.get("wie") or "")[:80], int(who) if who.isdigit() and c.users.is_allowed(int(who)) else 0))


@router.post("/neu/idee/nein")
async def idea_no(c: Ctx = Depends(ctx)) -> Response:
    """"Nichts davon": remembered, so it does not come again."""
    oid = str((await c.form()).get("offer") or "")
    if c.tools.owner_ok("offer", oid, c.uid, c.uid):
        c.tools.reject_offer(oid, c.uid)
    return c.note("Gemerkt, das schlage ich dir nicht mehr vor.")

