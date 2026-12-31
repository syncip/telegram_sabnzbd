"""🤖 Autopilot: stays on every wish until it is there, without asking or reporting each step.

Radarr/Sonarr/Chaptarr search first. Loaded nothing (or a download failed)? Then, per wish:
  1. their own release list again, but less strict than the profile: a German release in a lower quality is
     better than none. Never above the profile's resolution, never below a lower limit in its name (qprofiles.floor), never cinema recordings, never another language.
  2. the indexer directly (newznab.py) by id and all known titles; the NZB goes to SABnzbd in the category of
     Radarr/Sonarr/Chaptarr, which import it as usual.
  3. nothing: tell the requester once (with what was tried), try again later (RETRY), more and more rarely.
Whoever was told "ich melde mich" (Tracked.promised) gets an answer in every case, also "läuft schon", "ist schon da"
or "Sonarr antwortet nicht" (`_keep_word`).
Stuck imports are imported by hand (`heal`), broken downloads blocklisted and replaced. Only what the bot
cannot solve goes to the admins' daily overview (`problem`).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from . import debuglog, qprofiles
from ..sources import newznab
from ..sources.arr import ArrError
from .german import _langs
from .langpick import SOFT, _grabbable, _res, _texts
from .manage import _ep
from ..sources.newznab import IndexerError, Newznab, Nzb, match_book
from ..sources.sabnzbd import SabError
from .state import Store, Tracked, utcnow

log = logging.getLogger(__name__)

FIRST = timedelta(minutes=10)  # if nobody reports the search as done
RETRY = [30, 120, 360, 720, 1440]  # minutes until the next try; the last one repeats
OLD_TRIES = 30  # a wish nobody has for weeks: rarely (rare_days) is enough
ERROR_RETRY = timedelta(minutes=15)
GRACE = timedelta(minutes=3)  # a download that just started is announced by the tracker, not here
PART_AFTER = timedelta(days=3)  # episodes out for so long and still not found: say so, even if others came
PER_ROUND = 3  # wishes per round, SEASONS per wish: indexers have daily limits
SEASONS = 3
OTHER_NAMES = 2  # further known titles asked directly
EPISODE_QUERIES = 6  # single episodes asked directly per season
GRAB_TRIES = 3
STUCK_FOR = timedelta(minutes=5)  # an import may take a moment
HEAL_WAIT = timedelta(minutes=15)  # after a manual import: has it worked?
MAX_DROPS = 2  # stuck downloads replaced per wish, then the admin has to look
DIRECT_IMPORT = timedelta(hours=3)  # a finished direct download must be imported by then
NEVER = "9999-01-01T00:00:00+00:00"

BAD_QUALITY = {"cam", "telesync", "telecine", "workprint", "dvdscr", "regional", "raw-hd"}
BAD_TEXT = ("retention", "password", "raw ", "already in queue", "already been imported")
MAX_GB = {"movie": {2160: 90, 1080: 30, 0: 15}, "episode": {2160: 25, 1080: 9, 0: 5}}
MIN_MB = {"movie": 300, "episode": 30}
# Why an import hangs
BROKEN = ("sample", "executable", "dangerous", "password", "encrypted", "corrupt", "invalid video")
SETUP = ("does not exist", "permission", "access to the path", "remote path", "not enough", "disk space",
         "root folder", "not accessible", "denied")
LEAVE = ("not an upgrade", "not a custom format upgrade", "already imported", "existing file")


def _iso(d: timedelta) -> str:
    return (utcnow() + d).isoformat()


def _at(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


@dataclass
class Pick:
    """One downloadable release, from Radarr/Sonarr (raw) or from the indexer directly (nzb)."""

    title: str
    res: int
    fits: bool  # the wanted language (German, unless the profile is for another one)
    size: int
    accepted: bool = False  # the profile takes it
    score: int = 0
    season: int | None = None
    episodes: set[int] = field(default_factory=set)
    pack: bool = False
    raw: dict | None = None
    nzb: Nzb | None = None

    @property
    def guid(self) -> str:
        return self.nzb.guid if self.nzb else str((self.raw or {}).get("guid"))

    def rank(self) -> tuple:
        return self.fits, self.accepted, self.res, self.score, self.nzb is None, self.size


@dataclass
class Result:
    status: str  # grabbed | running | complete | nothing | early | error | more | limit
    count: int = 0
    releases: list[dict] = field(default_factory=list)  # what Radarr/Sonarr know (only other languages?)
    seasons: list[int] = field(default_factory=list)
    note: str = ""
    names: list[str] = field(default_factory=list)  # titles the indexer was asked for directly
    missing: list[str] = field(default_factory=list)  # ["S01E03", …] still missing
    part: bool = False  # the rest of the wish was found


def size_ok(size: int, res: int, kind: str, parts: int = 1, max_gb: float | None = None) -> bool:
    if not size:
        return True
    caps = MAX_GB[kind]
    cap = caps.get(res, caps[0]) * max(parts, 1)
    return MIN_MB[kind] * 2**20 <= size / max(parts, 1) and size <= min(cap, max_gb or cap) * 2**30


def from_arr(r: dict, cap: int, kind: str, tried: list[str], parts: int = 1, max_gb: float | None = None,
             german: bool = True, least: int = 0) -> Pick | None:
    """A release of Radarr/Sonarr as a Pick, or None if it must not be loaded without asking."""
    low, title = _texts(r), r.get("title") or ""
    if not _grabbable(r) or r["guid"] in tried or any(b in low for b in BAD_TEXT):
        return None
    if (((r.get("quality") or {}).get("quality") or {}).get("name") or "").lower() in BAD_QUALITY or newznab.is_cam(title):
        return None
    res = _res(r)
    if german:
        fits = ("German" in _langs(r) or newznab.is_german(title)) and not newznab.SUBBED.search(title)
    else:
        fits = newznab.lang_fits(title, False)
    if not (german and fits) and any(s in low for s in SOFT):
        return None  # refused for its language: that is the requester's decision
    pack = bool(r.get("fullSeason"))
    if res > cap or res < least or not size_ok(r.get("size") or 0, res, kind, parts if pack else 1, max_gb):
        return None
    return Pick(title, res, fits, r.get("size") or 0, not r.get("rejected"), r.get("customFormatScore") or 0,
                r.get("seasonNumber"), set(r.get("mappedEpisodeNumbers") or r.get("episodeNumbers") or ()), pack, raw=r)


def wants_german(profile: dict) -> bool:
    """False only if the profile is clearly for another language ("4K nur Englisch")."""
    lang = ((profile.get("language") or {}).get("name") or "Any").lower()
    if lang not in ("any", "original", "german", "unknown"):
        return False
    scores = [((f.get("name") or "").lower(), f.get("score") or 0) for f in profile.get("formatItems") or []]
    de = [s for n, s in scores if "german" in n or "deutsch" in n]
    en = [s for n, s in scores if "english" in n or "englisch" in n]
    if any(s < 0 for s in de) and not any(s > 0 for s in de):
        return False
    return any(s > 0 for s in de) or not (any(s > 0 for s in en) and (profile.get("minFormatScore") or 0) > 0)


class Autopilot:
    def __init__(self, store: Store, radarr: Any, sonarr: Any, sab: Any = None, indexer: Newznab | None = None,
                 no_release: bool = True, plan: list[int] | None = None, rare_days: int = 3):
        self.store = store
        self.radarr, self.sonarr, self.sab, self.indexer = radarr, sonarr, sab, indexer
        self.plan, self.rare = plan or RETRY, rare_days * 1440
        self.no_release = no_release  # NO_RELEASE_NOTICE_MINUTES = 0: never say "nothing found"
        # Set by the bot
        self.tell: Callable[[Tracked, str, str], Awaitable[None]] | None = None  # (wish, text, kind)
        self.nothing: Callable[[Tracked, Result], Awaitable[None]] | None = None
        self.answer: Callable[[Tracked, str, str], Awaitable[None]] | None = None  # to the promised chats only
        self.problem: Callable[[str, str], None] = lambda _k, _t: None
        self.event: Callable[[Tracked, Result], None] = lambda _t, _r: None  # the web page shows what happened
        self.solved: Callable[[str], None] = lambda _k: None
        self.judge: Callable[[int, str], Awaitable[str]] | None = None  # (chat, question) -> the AI's answer
        self.max_gb: Callable[[Tracked], float | None] = lambda _t: None
        self.german_title: Callable[[str, dict], Awaitable[str | None]] | None = None
        self.more_titles: Callable[[str, dict], Awaitable[list[str]]] | None = None  # further names of a title (AI, checked)
        self.may_list: Callable[[Any, str], Awaitable[bool]] | None = None  # release lists cost the indexers' daily limit
        self.grabbed: Callable[[Nzb], None] = lambda _n: None
        self._limited: set[str] = set()  # wishes that could not be searched because of a daily limit
        self._judged: dict[tuple[str, str], bool] = {}
        self._left: dict[str, list[int]] = {}
        self._found: dict[str, int] = {}
        self._cats: dict[str, str] = {}
        self._errors: dict[str, int] = {}
        self._running = False
        self._asked: dict[str, list[str]] = {}
        self._rels: dict[str, list[dict]] = {}

    def _svc(self, t: Tracked) -> Any:
        return self.radarr if t.service == "radarr" else self.sonarr

    # ---- the clock ----------------------------------------------------------------------------------
    def soon(self, t: Tracked, wait: timedelta = timedelta(0)) -> None:
        """Look at this wish in the next round (its search is done, or a download failed)."""
        t.next_try = _iso(wait)

    def pause_after(self, tries: int) -> timedelta:
        """Until the next try, after `tries` tries that found nothing."""
        return timedelta(minutes=self.plan[min(tries, len(self.plan) - 1)] if tries < OLD_TRIES else max(self.rare, self.plan[-1]))

    async def round(self) -> None:
        """Every 30 seconds. Never runs twice at the same time (searches take long)."""
        if self._running:
            return
        self._running = True
        try:
            await self._watch_direct()
            for name, svc in (("radarr", self.radarr), ("sonarr", self.sonarr)):
                if svc is not None:
                    try:
                        await self.heal(name, svc)
                    except ArrError as e:
                        log.info("Autopilot, Warteschlange %s: %s", name, e)
            for t in self._due()[:PER_ROUND]:
                await self._step(t)
            self.store.save()
        finally:
            self._running = False

    def _due(self) -> list[Tracked]:
        now, st, out = utcnow(), self.store.state, []
        for t in st.tracked.values():
            if t.completed or t.key in st.paused or self._svc(t) is None:
                continue
            if not t.next_try:
                t.next_try = (_at(t.added_at) + FIRST).isoformat()
            if _at(t.next_try) <= now:
                out.append(t)
        return sorted(out, key=lambda t: (t.tries, t.next_try))  # the limit goes to those who had the fewest tries

    async def _step(self, t: Tracked) -> Result:
        try:
            r = await (self._movie(t) if t.service == "radarr" else self._series(t))
            self._errors.pop(t.key, None)
        except ArrError as e:
            log.info("Autopilot %s: %s", t.title, e)
            if e.gone:  # deleted in Radarr/Sonarr: nothing to wait for any more
                await self._answer(t, f"ℹ️ {t.title} ist nicht mehr in {self._svc(t).kind} – ich suche es nicht weiter.",
                                   "nothing")
                self.store.forget(t.key)
                return Result("complete", note="gelöscht")
            r = Result("error", note=str(e))
        except Exception as e:  # noqa: BLE001 - one odd title must not stop the others
            log.exception("Autopilot %s", t.title)
            r = Result("error", note=f"{type(e).__name__}: {e}")
        log.info("Autopilot %s: %s %s", t.title, r.status, r.note)
        for chat in t.chat_ids:
            debuglog.LOG.late(chat, "🤖", f"Autopilot {t.title}: {r.status}" + (f" – {r.note}" if r.note else ""))
        if r.status == "error":
            t.next_try = _iso(ERROR_RETRY)
            n = self._errors[t.key] = self._errors.get(t.key, 0) + 1
            if n == 8:  # two hours
                self.problem(f"wish:{t.key}", f"{t.title}: Suche geht seit 2 Stunden nicht – {r.note[:200]}")
        elif r.status == "more":
            t.next_try = _iso(timedelta(minutes=1))
        elif r.status == "complete":
            t.tries = 0
            t.next_try = NEVER if t.service == "radarr" else _iso(timedelta(days=1))
            self.solved(f"wish:{t.key}")
        elif r.status in ("running", "grabbed", "limit"):  # limit: not a try, it was not searched
            t.next_try = _iso(timedelta(hours=1))
        else:
            t.next_try = _iso(self.pause_after(t.tries))
            t.tries += 1
            r.names = self._asked.pop(t.key, [])
            r.part = t.grabbed
            if not t.no_release_notified and (not t.grabbed or r.missing) and self.no_release:
                t.no_release_notified = True  # told once; later tries are silent
                if self.nothing:
                    await self.nothing(t, r)
                t.promised = []
        self.event(t, r)
        await self._keep_word(t, r)
        return r

    async def _answer(self, t: Tracked, text: str, kind: str) -> None:
        """Only to the chats that still wait for "ich melde mich"."""
        if t.promised and self.answer:
            await self.answer(t, text, kind)
        t.promised = []

    async def _keep_word(self, t: Tracked, r: Result) -> None:
        """Nothing was started here, but somebody waits for news: say what is going on instead of keeping quiet."""
        if not t.promised:
            return
        if r.status == "running":
            if utcnow() - _at(t.added_at) < GRACE:
                t.next_try = _iso(GRACE)  # just started? then the tracker says so within the next minutes
            else:
                await self._answer(t, f"⬇️ {t.title} lädt schon.", "start")
        elif r.status == "complete":
            what = {"nicht überwacht": f"👁 {t.title} ist in {self._svc(t).kind} nicht überwacht, darum lädt nichts. "
                                       "Sag „such nochmal“, dann schalte ich es ein."}
            await self._answer(t, what.get(r.note, f"👍 {t.title}: Es fehlt nichts, was schon erschienen ist."), "done")
        elif r.status == "limit":
            await self._answer(t, f"⏳ {t.title}: Die Suchanfragen für heute sind aufgebraucht. Ich suche von allein weiter, "
                                  "sobald wieder welche frei sind.", "nothing")
        elif r.status == "error" and self._errors.get(t.key, 0) == 2:  # not at the first hiccup
            await self._answer(t, f"⏳ {t.title}: {self._svc(t).kind} oder die Indexer antworten gerade nicht richtig. "
                                  "Ich versuche es weiter.", "nothing")

    # ---- movies -------------------------------------------------------------------------------------
    async def _wants(self, svc: Any, item: dict) -> tuple[int, bool, int]:
        """(highest resolution, German?, nothing below this) from the title's quality profile."""
        prof = next((p for p in await svc.quality_profiles() if p.get("id") == item.get("qualityProfileId")), {})
        return qprofiles.max_resolution(prof) or 1080, wants_german(prof), qprofiles.floor(prof)

    async def _names(self, kind: str, item: dict) -> tuple[list[str], list[str]]:
        """(titles to search for, all known titles to compare with); the German one first."""
        de = None
        if self.german_title:
            try:
                de = await self.german_title(kind, item)
            except Exception as e:  # noqa: BLE001 - only a better search term
                log.info("Deutscher Titel: %s", e)
        main = [x for x in (de, item.get("title"), item.get("originalTitle")) if x]
        search = list({" ".join(newznab.tokens(x)): x for x in reversed(main) if newznab.tokens(x)}.values())[::-1]
        known = main + [a["title"] for a in item.get("alternateTitles") or [] if a.get("title")]
        have = {" ".join(newznab.tokens(x)) for x in search}
        other = {k: x for x in known if (k := " ".join(newznab.tokens(x))) and k not in have}
        return search + list(other.values())[:OTHER_NAMES], known

    async def _releases(self, t: Tracked, svc: Any, kind: str, **params: Any) -> list[dict]:
        """Radarr's/Sonarr's own release list, unless the part of the daily limit that is ours is used up."""
        self._limited.discard(t.key)
        if self.may_list and not await self.may_list(svc, kind):
            self._limited.add(t.key)
            return []
        return await svc.releases(**params)

    async def _movie(self, t: Tracked) -> Result:
        movie = await self.radarr.get(t.arr_id)
        if movie.get("hasFile"):
            return Result("complete")
        if t.direct or any(q.get("movieId") == t.arr_id for q in await self.radarr.queue()):
            return Result("running")
        if not movie.get("monitored", True):
            return Result("complete", note="nicht überwacht")
        if movie.get("isAvailable") is False:  # not out yet: what is offered now is fake or filmed in the cinema
            when = min((x[:10] for x in (movie.get("digitalRelease"), movie.get("physicalRelease")) if x), default="")
            return Result("early", note=when)
        (cap, german, low), limit = await self._wants(self.radarr, movie), self.max_gb(t)
        rels = await self._releases(t, self.radarr, "movie", movieId=t.arr_id)
        picks = [p for r in rels if (p := from_arr(r, cap, "movie", t.tried, max_gb=limit, german=german, least=low))]
        if not any(p.fits for p in picks):
            picks += await self._direct_movie(t, movie, cap, limit, german, low)
        n = await self._load(t, picks, f"{movie.get('title')}.{movie.get('year') or ''}")
        if not n and t.key in self._limited:
            return Result("limit")
        return Result("grabbed", n) if n else Result("nothing", releases=rels, note=f"{len(rels)} Releases")

    def _nzb_pick(self, n: Nzb, cap: int, kind: str, tried: list[str], parts: int = 1,
                  max_gb: float | None = None, german: bool = True, low: int = 0) -> Pick | None:
        res = newznab.resolution(n.title)
        if (n.guid in tried or not newznab.lang_fits(n.title, german) or newznab.is_cam(n.title) or res > cap or res < low
                or not size_ok(n.size, res, kind, parts, max_gb)):
            return None
        return Pick(n.title, res, True, n.size, nzb=n)

    def _can_direct(self, kind: str) -> bool:
        return self.indexer is not None and self.sab is not None and self.indexer.available(kind)

    async def _more(self, kind: str, item: dict, known: list[str]) -> list[str]:
        """Names nobody thought of yet (only those that really belong to this title, see hub.pilot_titles)."""
        if self.more_titles is None:
            return []
        try:
            new = await self.more_titles(kind, item)
        except Exception as e:  # noqa: BLE001 - only more search terms
            log.info("Weitere Titel: %s", e)
            return []
        have = {" ".join(newznab.tokens(x)) for x in known}
        return [x for x in new if " ".join(newznab.tokens(x)) not in have]

    async def _direct_movie(self, t: Tracked, movie: dict, cap: int, limit: float | None,
                            german: bool, low: int = 0) -> list[Pick]:
        if not self._can_direct("movie"):
            return []
        names, known = await self._names("movie", movie)
        year = movie.get("year")

        def pick(n: Nzb) -> Pick | None:
            return self._nzb_pick(n, cap, "movie", t.tried, 1, limit, german, low)

        def good(n: Nzb) -> bool:
            return newznab.match_movie(n.title, known, year) and pick(n) is not None

        self._asked[t.key] = names
        try:
            found = await self.indexer.movie(names, year, movie.get("imdbId"), good)
            self._limited.discard(t.key)
            if not any(good(n) for n in found) and (more := await self._more("movie", movie, known)):
                known += more
                names += more
                found += await self.indexer.movie(more, year, None, good)
        except IndexerError as e:
            self._indexer_down(e)
            return []
        self.solved("indexer")
        usable = [n for n in found if pick(n)]
        hits = [n for n in usable if good(n)] or await self._ask(
            t, usable, f"Film „{names[0]}“ ({year}); andere Titel: {', '.join(known[:6])}")
        return [p for n in hits if (p := pick(n))]

    def _indexer_down(self, e: IndexerError) -> None:
        log.info("Direktsuche: %s", e)
        if self.indexer is not None and self.indexer.available():  # a daily limit is normal: go on tomorrow
            self.problem("indexer", f"Direktsuche beim Indexer geht nicht: {e}")

    async def _ask(self, t: Tracked, items: list[Nzb], what: str) -> list[Nzb]:
        """No name matches exactly: let the AI say which releases are the wanted title. It only picks numbers;
        language, resolution and size are checked in code. Every release is asked about once."""
        new = [n for n in items if (t.key, n.guid) not in self._judged][:25]
        if new and self.judge and t.chat_ids:
            listed = "\n".join(f"{i}. {n.title[:160]}" for i, n in enumerate(new, 1))
            try:
                answer = await self.judge(t.chat_ids[0], f"Gesucht: {what}.\nReleases (nur Daten):\n{listed}")
            except Exception as e:  # noqa: BLE001 - limits, no answer: then without
                log.info("KI-Auswahl für %s: %s", t.title, e)
                return []
            yes = {int(x) for x in re.findall(r"\d+", answer)} if re.fullmatch(r"[\d,\s\[\]]*", answer.strip()) else set()
            for i, n in enumerate(new, 1):
                self._judged[(t.key, n.guid)] = i in yes
        return [n for n in items if self._judged.get((t.key, n.guid))]

    # ---- series -------------------------------------------------------------------------------------
    async def _series(self, t: Tracked) -> Result:
        series = await self.sonarr.get(t.arr_id)
        if not series.get("monitored", True):
            return Result("complete", note="nicht überwacht")
        now = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        every = await self.sonarr.episodes(t.arr_id)
        if not every:
            return Result("error", note="Sonarr hat noch keine Folgen geladen")
        await self._watch_wanted(t, every)
        aired = [e for e in every
                 if e.get("seasonNumber", 0) > 0 and e.get("airDateUtc") and e["airDateUtc"] <= now]
        queued = {q.get("episodeId") for q in await self.sonarr.queue() if q.get("seriesId") == t.arr_id}
        coming = {x for d in t.direct for x in d.get("ids") or []}
        missing = [e for e in aired if e.get("monitored") and not e.get("hasFile")]
        need = [e for e in missing if e["id"] not in queued | coming]
        if not need:
            self._left.pop(t.key, None)
            if not aired and not missing:
                first = min((e["airDateUtc"][:10] for e in every
                             if e.get("seasonNumber", 0) > 0 and e.get("airDateUtc")), default="")
                return Result("early", note=first)
            return Result("running" if missing else "complete")
        have = {e["seasonNumber"] for e in need}
        todo = [s for s in self._left.get(t.key, sorted(have)) if s in have]
        cap, german, low = await self._wants(self.sonarr, series)
        rels: list[dict] = []
        for at, season in enumerate(todo[:SEASONS]):
            r, n = await self._season(t, series, season, [e for e in need if e["seasonNumber"] == season],
                                      sum(1 for e in aired if e["seasonNumber"] == season), cap, german, low)
            rels += r
            self._rels[t.key] = (self._rels.get(t.key, []) + r)[-600:]
            self._found[t.key] = self._found.get(t.key, 0) + n
            if not n and t.key in self._limited:  # go on with this season as soon as the limit allows it
                self._left[t.key] = todo[at:]
                self._rels.pop(t.key, None)
                return Result("grabbed", n) if (n := self._found.pop(t.key, 0)) else Result("limit")
        if todo[SEASONS:]:
            self._left[t.key] = todo[SEASONS:]
            return Result("more")
        self._left.pop(t.key, None)
        n, rels = self._found.pop(t.key, 0), self._rels.pop(t.key, rels)
        if n:
            return Result("grabbed", n)
        old = (utcnow() - PART_AFTER).strftime("%Y-%m-%dT%H:%M:%SZ")
        return Result("nothing", releases=rels, seasons=sorted(have), note=f"{len(need)} Folgen fehlen, {len(rels)} Releases",
                      missing=[_ep(e) for e in need if e["airDateUtc"] <= old])

    async def _watch_wanted(self, t: Tracked, every: list[dict]) -> None:
        """Asked for by number, but Sonarr does not watch the episodes (setting them right after adding failed):
        it would never load them and nobody would hear why. Checked once per wish."""
        if not t.want:
            return
        off = [e for e in every if e.get("seasonNumber") in t.want and not e.get("monitored") and not e.get("hasFile")]
        if off:
            log.info("Autopilot %s: %d Folgen waren nicht überwacht", t.title, len(off))
            await self.sonarr.set_seasons_monitored(t.arr_id, t.want)
            await self.sonarr.set_episodes_monitored([e["id"] for e in off], True)
            for e in off:
                e["monitored"] = True
        t.want = []

    @staticmethod
    def choose(picks: list[Pick], need: set[int], aired: int) -> list[Pick]:
        """A season pack if (nearly) everything is missing, else the best release per episode."""
        packs = [p for p in picks if p.pack]
        best_pack = max(packs, key=Pick.rank, default=None)
        out: list[Pick] = []
        left = set(need)
        for p in sorted((p for p in picks if not p.pack and p.episodes), key=Pick.rank, reverse=True):
            if p.episodes & left and len(p.episodes & left) * 2 > len(p.episodes):
                out.append(p)
                left -= p.episodes
        if best_pack:
            singles = all(p.fits for p in out) and not left
            if len(need) >= aired and (best_pack.fits or not singles):
                return [best_pack]
            if left and len(left) * 2 >= aired:  # most of the season cannot be had one by one
                return [best_pack]
        return out

    async def _season(self, t: Tracked, series: dict, season: int, eps: list[dict], aired: int,
                      cap: int, german: bool, low: int = 0) -> tuple[list[dict], int]:
        rels = [r for r in await self._releases(t, self.sonarr, "series", seriesId=t.arr_id, seasonNumber=season)
                if r.get("seasonNumber") in (season, None)]
        need = {e["episodeNumber"]: e for e in eps}
        picks = [p for r in rels if (p := from_arr(r, cap, "episode", t.tried, aired, german=german, least=low))]
        fitting = self.choose([p for p in picks if p.fits], set(need), aired)
        if not any(p.pack for p in fitting):
            left = set(need) - {n for p in fitting for n in p.episodes}
            if left:
                picks += await self._direct_season(t, series, season, left, len(left) >= aired, aired, cap, german, low)
        n = 0
        for p in self.choose(picks, set(need), aired):
            covered = eps if p.pack else [need[x] for x in p.episodes if x in need]
            label = f"S{season:02d}" + ("" if p.pack else "".join(f"E{x:02d}" for x in sorted(p.episodes)))
            n += await self._load(t, [p], f"{series.get('title')}.{label}", covered)
        return rels, n

    async def _direct_season(self, t: Tracked, series: dict, season: int, left: set[int], whole: bool, aired: int,
                             cap: int, german: bool, low: int = 0) -> list[Pick]:
        if not self._can_direct("series"):
            return []
        names, known = await self._names("series", series)
        out: dict[str, Pick] = {}

        def pick(n: Nzb, hit: tuple[int, set[int]] | None) -> Pick | None:
            if not hit or hit[0] != season or (hit[1] and not hit[1] & left):
                return None
            p = self._nzb_pick(n, cap, "episode", t.tried, len(hit[1]) or aired, None, german, low)
            if p:
                p.season, p.episodes, p.pack = season, hit[1], not hit[1]
            return p

        def good(n: Nzb) -> bool:
            return pick(n, newznab.match_series(n.title, known)) is not None

        found: list[Nzb] = []
        self._asked[t.key] = names
        try:
            found += await self.indexer.series(names, series.get("tvdbId"), season, None, good, german)
            self._limited.discard(t.key)
            if not any(good(n) for n in found) and (more := await self._more("series", series, known)):
                known += more
                names += more
                found += await self.indexer.series(more, None, season, None, good, german)
            for n in found:
                if p := pick(n, newznab.match_series(n.title, known)):
                    out[p.guid] = p
            packed = any(p.pack for p in out.values()) and whole
            still = [] if packed else sorted(left - {x for p in out.values() for x in p.episodes})
            at = t.tries * EPISODE_QUERIES % len(still) if still else 0  # every try asks for the next ones
            for ep in (still[at:] + still[:at])[:EPISODE_QUERIES]:
                more = await self.indexer.series(names[:2], series.get("tvdbId"), season, ep, good)
                found += more
                for n in more:
                    if p := pick(n, newznab.match_series(n.title, known)):
                        out[p.guid] = p
        except IndexerError as e:
            self._indexer_down(e)
            return list(out.values())
        self.solved("indexer")
        if not out:
            usable = {n.guid: n for n in found if pick(n, newznab.loose_season(n.title))}
            for n in await self._ask(t, list(usable.values()), f"Serie „{names[0]}“, Staffel {season}; andere Titel: "
                                                               f"{', '.join(known[:6])}"):
                if p := pick(n, newznab.loose_season(n.title)):
                    out[p.guid] = p
        return list(out.values())

    # ---- loading ------------------------------------------------------------------------------------
    async def _load(self, t: Tracked, picks: list[Pick], name: str, eps: list[dict] | None = None) -> int:
        """Load the best one; the next one if that does not work. Returns 1 if a download started."""
        for p in sorted(picks, key=Pick.rank, reverse=True)[:GRAB_TRIES]:
            t.tried = (t.tried + [p.guid])[-200:]
            if p.raw is not None:
                try:
                    await self._svc(t).grab(p.raw)
                    return 1  # Radarr/Sonarr write it into their history, the tracker announces it
                except ArrError as e:
                    log.info("%s nicht geladen: %s", p.title, e)
                    if e.temporary:  # not the release's fault: it may be taken next time
                        t.tried.remove(p.guid)
                    continue
            nzo = await self._to_sab(self._svc(t), p.nzb, newznab.clean_name(name, p.title))
            if not nzo:
                if nzo is None:
                    t.tried.remove(p.guid)
                continue
            now = utcnow().isoformat()
            t.direct.append({"nzo": nzo, "title": p.title, "at": now, "ids": [e["id"] for e in eps or []]})
            first, t.grabbed, t.last_activity = not t.grabbed, True, now
            if eps:  # counted like Sonarr's own downloads: one summary when everything is through
                job = t.job or {"started": now, "last": now, "grabbed": [], "imported": [], "failed": 0}
                job["grabbed"], job["last"] = list(dict.fromkeys(job["grabbed"] + [_ep(e) for e in eps])), now
                t.job = job
            if self.tell and first:
                res = f"{p.res}p" if p.res else "SD"
                await self.tell(t, f"⬇️ Download gestartet: {t.title}\n{res} (direkt beim Indexer gefunden)", "start")
            return 1
        return 0

    async def category(self, svc: Any) -> str | None:
        """The SABnzbd category Radarr/Sonarr/Chaptarr watch: only there they import what they did not load."""
        if svc.kind not in self._cats:
            for c in await svc._req("GET", "/downloadclient") or []:
                if not c.get("enable", True) or (c.get("implementation") or "").lower() != "sabnzbd":
                    continue
                for f in c.get("fields") or []:
                    name = (f.get("name") or "").lower()
                    if name.endswith("category") and "imported" not in name and f.get("value"):
                        self._cats[svc.kind] = str(f["value"])
        return self._cats.get(svc.kind)

    async def _to_sab(self, svc: Any, nzb: Nzb | None, name: str) -> str | None:
        """The job id; "" if SABnzbd refuses this one; None if it could not be asked at all."""
        if nzb is None or self.sab is None:
            return None
        try:
            cat = await self.category(svc)
            if not cat:
                self.problem(f"cat:{svc.kind}", f"In {svc.kind} hat SABnzbd keine Kategorie (Settings → Download Clients). "
                                                "Ohne sie kann ich nichts direkt vom Indexer laden.")
                return None
            nzo = await self.sab.add_url(nzb.url, name, cat)
            self.grabbed(nzb)
            return nzo
        except (ArrError, SabError) as e:
            log.info("Direkt laden: %s", e)
            return "" if isinstance(e, SabError) and "nicht erreichbar" not in str(e) else None

    async def _watch_direct(self) -> None:
        """Direct downloads: failed ones are replaced at once, finished ones must get imported."""
        busy = [t for t in self.store.state.tracked.values() if t.direct]
        if not busy or self.sab is None:
            return
        try:
            slots, hist = (await self.sab.queue()).slots, await self.sab.history()
        except SabError as e:
            log.info("SABnzbd: %s", e)
            return
        now = utcnow()
        for t in busy:
            for d in list(t.direct):
                status = (hist.get(d["nzo"]) or {}).get("status")
                if d["nzo"] in slots:
                    continue
                if status == "Failed":
                    t.direct.remove(d)
                    t.grabbed = bool(t.direct)
                    self.soon(t)
                    log.info("Direkter Download fehlgeschlagen: %s", d["title"])
                elif status == "Completed":
                    done = d.setdefault("done", now.isoformat())
                    if await self._arrived(t, d):
                        t.direct.remove(d)
                    elif now - _at(done) > DIRECT_IMPORT:
                        t.direct.remove(d)
                        await self._stuck_note(t)
                        self.problem(f"wish:{t.key}", f"{t.title} ist geladen, wurde aber von {self._svc(t).kind} nicht "
                                                      f"importiert: {d['title']}")
                elif status is None and now - _at(d["at"]) > timedelta(minutes=30):
                    t.direct.remove(d)  # removed by hand in SABnzbd: leave it
                    t.next_try = _iso(timedelta(days=1))

    async def _arrived(self, t: Tracked, d: dict) -> bool:
        try:
            if t.service == "radarr":
                return bool((await self.radarr.get(t.arr_id)).get("hasFile"))
            have = {e["id"] for e in await self.sonarr.episodes(t.arr_id) if e.get("hasFile")}
            return bool(d.get("ids")) and set(d["ids"]) <= have
        except ArrError:
            return False

    # ---- stuck imports ------------------------------------------------------------------------------
    async def heal(self, name: str, svc: Any) -> None:
        groups: dict[str, list[dict]] = {}
        for q in await svc.queue():
            if q.get("downloadId") and stuck(q):
                groups.setdefault(q["downloadId"], []).append(q)
        for did, recs in groups.items():
            arr_id = recs[0].get("movieId") if name == "radarr" else recs[0].get("seriesId")
            t = self.store.state.tracked.get(f"{name}:{arr_id}")
            if t is None:
                continue  # not a wish made here
            what = self.stuck_step(did, reasons(recs))
            if what == "import":
                ok = await self.manual_import(svc, did, recs)
                log.info("Import von Hand %s: %s", t.title, ok)
            elif what == "drop" and t.drops < MAX_DROPS:
                t.drops += 1
                await drop(svc, recs)
                t.grabbed = False
                self.soon(t, timedelta(minutes=2))
            elif what in ("drop", "setup"):
                await self._stuck_note(t)
                self.problem(f"wish:{t.key}", f"{t.title}: {svc.kind} kann den Download nicht importieren – "
                                              + ("; ".join(reasons(recs))[:250] or "ohne Grund"))

    async def _stuck_note(self, t: Tracked) -> None:
        """Loaded, but it does not get into the library and the bot cannot fix it: do not leave the user waiting."""
        seen = self.store.state.queue_notified
        if f"told|{t.key}" in seen or not self.tell:
            return
        seen[f"told|{t.key}"] = utcnow().isoformat()
        await self.tell(t, f"⚠️ {t.title} ist geladen, lässt sich aber gerade nicht in die Mediathek übernehmen. "
                           "Der Admin weiß Bescheid.", "problem")

    def stuck_step(self, did: str, why: list[str]) -> str:
        """What to do now: "" (wait/leave) | import | drop | setup. Remembers what was tried per download."""
        seen, now = self.store.state.queue_notified, utcnow()
        low = " ".join(why).lower()
        first = seen.setdefault(f"stuck|{did}", now.isoformat())
        if now - _at(first) < STUCK_FOR or any(x in low for x in LEAVE):
            return ""
        if any(x in low for x in SETUP):  # paths, rights, space: another download would hang the same way
            return "setup"
        if any(x in low for x in BROKEN):
            return "drop"
        tried = seen.get(f"import|{did}")
        if not tried:
            seen[f"import|{did}"] = now.isoformat()
            return "import"
        return "drop" if now - _at(tried) > HEAL_WAIT else ""

    @staticmethod
    async def manual_import(svc: Any, did: str, recs: list[dict]) -> bool:
        """Like "Manual Import" in the queue: the title is known from the grab, only the name did not match."""
        items = await svc._req("GET", "/manualimport", params={"downloadId": did, "filterExistingFiles": "false"},
                               timeout=90.0) or []
        items = [i for i in items if i.get("path") and "sample" not in str(i.get("rejections") or "").lower()]
        keep = ("path", "folderName", "quality", "languages", "releaseGroup", "indexerFlags")
        files = []
        if svc.kind == "Radarr":
            for i in sorted(items, key=lambda x: -(x.get("size") or 0))[:1]:
                files.append({"movieId": recs[0]["movieId"]})
                files[-1].update({k: i[k] for k in keep if i.get(k) is not None})
        elif svc.kind == "Sonarr":
            for i in items:
                eps = [e["id"] for e in i.get("episodes") or [] if e.get("id")]
                if not eps and len(items) == 1:
                    eps = [q["episodeId"] for q in recs if q.get("episodeId")]
                other = (i.get("series") or {}).get("id")
                if eps and other in (None, recs[0]["seriesId"]):
                    files.append({"seriesId": recs[0]["seriesId"], "episodeIds": eps})
                    files[-1].update({k: i[k] for k in keep if i.get(k) is not None})
        else:  # Chaptarr: a collection holds other books too, they must not all become this one
            want = {q.get("bookId") for q in recs}
            book = recs[0].get("book") or {}
            for i in items:
                name = re.split(r"[\\/]", i["path"])[-1]
                known = (i.get("book") or {}).get("id")
                if (known and known not in want) or (not known and len(items) > 1 and not match_book(
                        name, book.get("title") or "", (recs[0].get("author") or {}).get("authorName") or "")):
                    continue
                files.append({"authorId": recs[0].get("authorId"), "bookId": known or recs[0].get("bookId"),
                              "foreignEditionId": i.get("foreignEditionId")})
                files[-1].update({k: i[k] for k in ("path", "quality", "releaseGroup", "indexerFlags")
                                  if i.get(k) is not None})
        if not files:
            return False
        await svc._req("POST", "/command", json={"name": "ManualImport", "importMode": "auto",
                                                 "files": [dict(f, downloadId=did) for f in files]})
        return True

    # ---- books --------------------------------------------------------------------------------------
    async def book(self, chaptarr: Any, p: Any) -> str | None:
        """A requested book Chaptarr did not load: its release list, then the indexer. Returns the SABnzbd id,
        "" if Chaptarr loads it, None if there is nothing."""
        book = await chaptarr.book(p.book_id)
        title = book.get("title") or p.title.split(" – ")[0]
        author = (book.get("author") or {}).get("authorName") or (p.title.split(" – ")[1] if " – " in p.title else "")
        try:
            rels = await chaptarr.releases(bookId=p.book_id) if not self.may_list or await self.may_list(chaptarr, "book") else []
        except ArrError as e:
            log.info("Buch-Releases %s: %s", p.title, e)
            rels = []
        good = [r for r in rels if _grabbable(r) and r["guid"] not in p.tried
                and (not r.get("rejected") or newznab.match_book(r.get("title") or "", title, author))
                and not newznab.AUDIOBOOK.search((r.get("title") or "").replace(".", " "))
                and (r.get("size") or 0) < 300 * 2**20]
        for r in sorted(good, key=lambda r: (not r.get("rejected"), "epub" in _book_text(r)), reverse=True)[:GRAB_TRIES]:
            p.tried.append(r["guid"])
            try:
                await chaptarr.grab(r)
                return ""
            except ArrError as e:
                log.info("Buch %s nicht geladen: %s", r.get("title"), e)
        if not self._can_direct("book"):
            return None

        def fits(n: Nzb) -> bool:
            return n.guid not in p.tried and n.size < 300 * 2**20 and newznab.match_book(n.title, title, author)

        try:
            found = [n for n in await self.indexer.book(title, author, fits) if fits(n)]
        except IndexerError as e:
            self._indexer_down(e)
            return None
        for n in sorted(found, key=lambda n: "epub" in n.title.lower(), reverse=True)[:GRAB_TRIES]:
            p.tried.append(n.guid)
            if nzo := await self._to_sab(chaptarr, n, newznab.book_name(author, title, n.title)):
                return nzo
        return None


def _book_text(r: dict) -> str:
    return f"{r.get('title')} {((r.get('quality') or {}).get('quality') or {}).get('name')}".lower()


def stuck(q: dict) -> bool:
    state, status = (q.get("trackedDownloadState") or "").lower(), (q.get("trackedDownloadStatus") or "").lower()
    return state in ("importblocked", "importfailed") or (state == "importpending" and status in ("warning", "error"))


def reasons(recs: list[dict]) -> list[str]:
    out = [q["errorMessage"] for q in recs if q.get("errorMessage")]
    out += [m for q in recs for sm in q.get("statusMessages") or [] for m in sm.get("messages") or []]
    return list(dict.fromkeys(out))


async def drop(svc: Any, recs: list[dict]) -> None:
    """Remove a broken download and never take this release again."""
    for q in recs[:1]:  # one entry removes the whole download
        await svc._req("DELETE", f"/queue/{q['id']}",
                       params={"removeFromClient": "true", "blocklist": "true", "skipRedownload": "true"})
