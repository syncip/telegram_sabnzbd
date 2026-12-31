"""What the bot says, it does: empty promises of the AI, answers for every wish, finding a title (offline)."""

import asyncio
from datetime import timedelta

import httpx
import pytest

from arrbot.ai import agent as agent_mod
from arrbot.core import langpick
from arrbot.ai.agent import Agent, empty_promise
from arrbot.ai.llm import ToolCall, Turn
from arrbot.sources.sabnzbd import SABnzbd
from arrbot.core.state import Store, utcnow
from arrbot.ai.tools import ToolRunner, mute
from arrbot.ai.tooltypes import promise
from arrbot.core.tracker import Tracker

from .test_autopilot import World, go, rel
from .test_bot import ScriptedLLM, make

ADD = Turn("assistant", tool_calls=[ToolCall("2", "add_movie", {"tmdb_id": 693134})])


# ---- the AI only talks -----------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Ich suche Dark und melde mich, wenn der Download startet.", "Alles klar! Ich gebe dir Bescheid.",
    "✅ Dark wurde hinzugefügt.", "Die Suche nach Dark ist gestartet.", "Einen Moment, bitte.",
    "Dann melde ich mich, sobald es losgeht.", "Ich werde die Serie jetzt suchen.", "Ich lade **Dark** für dich."])
def test_promises_are_recognised(text):
    assert empty_promise(text)


@pytest.mark.parametrize("text", [
    "Meinst du den Film oder die Serie?", "Soll ich Staffel 2 suchen?", "Dune ist schon in der Bibliothek.",
    "Die Serie wurde bereits hinzugefügt.", "Ich finde „Drak“ nicht. Schick mir einen Link oder das Jahr.",
    "Wenn du willst, suche ich danach.", "Gern!", "Der Film ist von 2021.", "Das kann ich leider nicht."])
def test_honest_answers_are_no_promise(text):
    assert not empty_promise(text)


def talk(tmp_path, script, text="lad dune 2"):
    fr, fs, radarr, sonarr, store = make(tmp_path)
    llm = ScriptedLLM(script)
    ag = Agent(llm, ToolRunner(radarr, sonarr, store, "released"), 30, 40)
    return fr, store, llm, ag, asyncio.run(ag.handle(42, text))


def test_a_promise_without_a_tool_is_sent_back_and_done(tmp_path):
    fr, store, llm, ag, reply = talk(tmp_path, [
        Turn("assistant", text="Ich suche Dune 2 und melde mich, wenn der Download startet."), ADD])
    assert 7 in fr.movies and "radarr:7" in store.state.tracked
    assert reply.startswith("✅ Dune: Part Two") and "Ich suche Dune 2" not in reply
    assert "kein Werkzeug" in llm.seen[1][-1].text


def test_a_second_empty_promise_becomes_an_honest_no(tmp_path):
    fr, _, _, _, reply = talk(tmp_path, [Turn("assistant", text="Ich kümmere mich darum."),
                                         Turn("assistant", text="Ich melde mich gleich.")])
    assert reply == agent_mod.NOT_DONE and not fr.movies
    _, _, _, _, reply = talk(tmp_path / "b", [Turn("assistant", text=""), Turn("assistant", text="")])
    assert reply == agent_mod.NOT_DONE  # it used to say "Erledigt."


def test_thanks_for_an_open_wish_is_small_talk(tmp_path):
    fr, fs, radarr, sonarr, store = make(tmp_path)
    store.track("radarr", 7, "Dune", 42)
    ag = Agent(ScriptedLLM([Turn("assistant", text="Gern! Ich melde mich, wenn er startet.")]),
               ToolRunner(radarr, sonarr, store, "released"), 30, 40)
    assert asyncio.run(ag.handle(42, "super, danke!")).startswith("Gern!")


def test_done_part_is_said_when_another_part_fails(tmp_path):
    both = Turn("assistant", tool_calls=[ToolCall("1", "add_movie", {"tmdb_id": 693134}),
                                         ToolCall("2", "add_movie", {"tmdb_id": 1, "quality_profile": "gibt es nicht"})])
    _, _, llm, _, reply = talk(tmp_path, [both, Turn("assistant", text="Das zweite Profil gibt es nicht.")])
    assert "✅ Dune: Part Two" in reply and "zweite Profil" in reply
    assert "Dune: Part Two" in llm.seen[1][-1].tool_results[0].content


def test_promise_only_says_what_will_come(tmp_path):
    store = Store(str(tmp_path))
    assert promise(store, 1) == "Ich melde mich, wenn der Download startet – oder wenn ich nichts finde."
    store.state.notify["1"] = {"start": False}
    assert "wenn es fertig ist" in promise(store, 1)
    store.state.notify["1"] = {"start": False, "done": False, "nothing": False}
    assert "melde" not in promise(store, 1)
    mute(store, 2, 30)
    assert "stumm" in promise(store, 2)


# ---- every wish gets an answer ----------------------------------------------------------------------------
def tracked(tmp_path, slots, pilot=object()):
    fr, fs, radarr, sonarr, store = make(tmp_path)
    sent = []

    async def send(chat, text, kb=None):
        sent.append((chat, text))

    sab = SABnzbd("http://sab", "k", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"queue": {"slots": slots, "kbpersec": "1000"}})))
    tr = Tracker(radarr, sonarr, store, send, 30, 30, sab=sab, pilot=pilot)
    for s in ("radarr", "sonarr"):
        store.state.cursors[s] = (utcnow() - timedelta(minutes=5)).isoformat()
    return fr, fs, store, tr, sent


def grab(i, did, **kw):
    return {"id": i, "eventType": "grabbed", "date": utcnow().isoformat(), "downloadId": did, **kw}


def test_start_is_never_swallowed_when_sabnzbd_does_not_show_it(tmp_path):
    fr, _, store, tr, sent = tracked(tmp_path, [])
    store.track("radarr", 7, "Dune", 42)
    fr.history = [grab(1, "x", movieId=7)]
    for _ in range(5):
        asyncio.run(tr.poll())
    assert sent == [(42, "⬇️ Download gestartet: Dune")] and not store.state.tracked["radarr:7"].promised


def test_ten_downloads_at_once_are_one_message(tmp_path):
    slots = []
    _, fs, store, tr, sent = tracked(tmp_path, slots)
    store.track("sonarr", 3, "Dark", 42)
    fs.queue = [{"seriesId": 3}]
    fs.history = [grab(n, f"d{n}", seriesId=3, episode={"seasonNumber": 1, "episodeNumber": n}) for n in range(1, 11)]
    asyncio.run(tr.poll())
    assert sent == []  # one more look for the finish time
    slots += [{"nzo_id": f"d{n}", "status": "Queued", "mb": "100", "mbleft": "100", "timeleft": "0:10:00"} for n in range(1, 11)]
    asyncio.run(tr.poll())
    assert len(sent) == 1 and "fertig ca." in sent[0][1]


def test_asked_again_while_the_series_loads(tmp_path):
    _, fs, store, tr, sent = tracked(tmp_path, [])
    t = store.track("sonarr", 3, "Dark", 42)
    fs.queue = [{"seriesId": 3}]

    def one(i, e):
        fs.history = [grab(i, f"d{i}", seriesId=3, episode={"seasonNumber": 2, "episodeNumber": e})]
        asyncio.run(tr._poll_history("sonarr", tr.services["sonarr"]))
        t.pending_downloads = []

    tr.pilot = None
    one(1, 1)
    one(2, 2)
    assert [c for c, _ in sent] == [42]
    store.track("sonarr", 3, "Dark", 43)  # somebody else wants it too: only they hear about the next download
    one(3, 3)
    one(4, 4)
    assert [c for c, _ in sent] == [42, 43]


def test_open_wishes_are_not_forgotten(tmp_path):
    _, _, store, tr, _ = tracked(tmp_path, [])
    old = (utcnow() - timedelta(days=90)).isoformat()
    store.track("radarr", 1, "Kommt erst noch", 42).last_activity = old
    done = store.track("radarr", 2, "Geladen", 42)
    done.last_activity, done.grabbed = old, True
    tr._cleanup()
    assert list(store.state.tracked) == ["radarr:1"]


def answers(w, tmp_path):
    p, said = w.pilot(tmp_path), []

    async def answer(t, text, kind):
        said.append((list(t.promised), text))

    p.answer = answer
    return p, said


def test_already_loading_or_there_is_said(tmp_path):
    w = World()
    p, said = answers(w, tmp_path)
    t = p.store.track("radarr", 7, "Die Welle", 42)
    w.queue = [{"movieId": 7}]
    go(p, t)
    assert said == [] and t.promised == [42]  # it may just have started: the tracker says so
    t.added_at = (utcnow() - timedelta(minutes=9)).isoformat()
    go(p, t)
    assert said == [([42], "⬇️ Die Welle lädt schon.")] and t.promised == []
    go(p, t)
    assert len(said) == 1
    p.store.track("radarr", 7, "Die Welle", 43)
    w.queue, w.movie = [], {**w.movie, "hasFile": True}
    go(p, t)
    assert said[-1][0] == [43] and "Es fehlt nichts" in said[-1][1]


def ep(n, season=1, **kw):
    return {"id": season * 100 + n, "seasonNumber": season, "episodeNumber": n, "monitored": True, "hasFile": False,
            "airDateUtc": "2020-01-01T00:00:00Z", **kw}


def test_series_without_episodes_or_not_started_yet(tmp_path):
    w = World()
    p, said = answers(w, tmp_path)
    t = p.store.track("sonarr", 3, "Dark", 42)
    go(p, t)  # Sonarr is still loading the list: not "complete"
    assert t.promised == [42] and t.next_try < (utcnow() + timedelta(hours=1)).isoformat()
    w.episodes = [ep(1, airDateUtc="2999-03-01T20:00:00Z")]
    go(p, t)
    assert w.nothing[0].status == "early" and w.nothing[0].note == "2999-03-01" and not t.promised


def test_wanted_season_that_sonarr_does_not_watch_is_switched_on(tmp_path):
    w = World()
    w.series["seasons"] = [{"seasonNumber": 1, "monitored": False}]
    w.episodes = [ep(1, monitored=False), ep(1, 2, monitored=False)]
    w.releases = [rel("Dark.S01E01.German.1080p.WEB-A", size=2 * 2**30, seasonNumber=1, episodeNumbers=[1])]
    p, _ = answers(w, tmp_path)
    t = p.store.track("sonarr", 3, "Dark", 42, seasons=[1])
    go(p, t)
    assert w.grabbed == ["Dark.S01E01.German.1080p.WEB-A"] and t.want == []


def test_missing_rest_is_said_once_and_every_try_asks_for_other_episodes(tmp_path):
    w = World()
    w.episodes = [ep(n) for n in range(1, 13)]
    p, _ = answers(w, tmp_path)
    t = p.store.track("sonarr", 3, "Dark", 42)
    t.grabbed = True
    go(p, t)
    first = {q["ep"] for q in w.queries if "ep" in q}
    w.queries.clear()
    go(p, t)
    second = {q["ep"] for q in w.queries if "ep" in q}
    assert len(first) == len(second) == 6 and not first & second
    assert len(w.nothing) == 1 and w.nothing[0].part and len(w.nothing[0].missing) == 12
    assert w.nothing[0].names == ["Dark"] and any(q.get("q") == "dark german" for q in w.queries)


def test_sabnzbd_away_does_not_use_up_the_release(tmp_path):
    w = World()
    w.nzbs = {"movie": [("Die.Welle.2008.German.1080p-A", "a", 9 * 2**30, 2040)]}
    p, _ = answers(w, tmp_path)
    t = p.store.track("radarr", 7, "Die Welle", 42)
    real, p.sab = p.sab, SABnzbd("http://sab", "k", transport=httpx.MockTransport(
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("weg"))))
    go(p, t)
    assert not t.direct and t.tried == []
    p.sab = real
    go(p, t)
    assert [d["title"] for d in t.direct] == ["Die.Welle.2008.German.1080p-A"]


def test_language_button_for_several_seasons_takes_each():
    rels = [rel(f"D.S0{s}", fullSeason=True, seasonNumber=s) for s in (1, 2)]
    assert [r["title"] for r in langpick.pick(rels)] == ["D.S01", "D.S02"]


# ---- finding a series -------------------------------------------------------------------------------------
class Tv:
    """Sonarr's title search (exact names only) and TMDB."""

    kind = "Sonarr"

    def __init__(self, names):
        self.names, self.asked = names, []

    async def lookup(self, q):
        self.asked.append(q)
        return [{"title": q, "tvdbId": i, "year": 2017} for n, i in self.names.items() if n.lower() == q.lower()]

    async def lookup_tvdb(self, i):
        return {"title": "Money Heist", "tvdbId": i, "year": 2017}


class Tmdb:
    def __init__(self, tv=(), movie=(), tvdb=7):
        self.ids, self.tvdb = {"series": list(tv), "movie": list(movie)}, tvdb

    async def search(self, kind, q, year=None):
        return [] if year == 1999 else self.ids[kind]

    async def tvdb_from_tv(self, _):
        return self.tvdb

    async def names(self, kind, _):
        return {"title": "Haus des Geldes", "original": "La casa de papel", "year": 2017}

    async def german_titles(self, *_):
        return {}


def search(tmp_path, tv, tmdb, query, year=None):
    tools = ToolRunner(None, tv, Store(str(tmp_path)), "released", tmdb=tmdb)
    return asyncio.run(tools._t_search_series(42, query, year))


def test_series_is_found_under_other_spellings(tmp_path):
    tv = Tv({"Dark": 5, "Mord & Totschlag": 6})
    assert search(tmp_path, tv, None, "Die Serie Dark Staffel 2")[0]["tvdb"] == 5
    assert search(tmp_path, tv, None, "Mord und Totschlag")[0]["tvdb"] == 6
    # wrong year from the AI, German title only TMDB knows
    assert search(tmp_path, Tv({}), Tmdb(tv=[1]), "Haus des Geldes", 1999)[0]["tvdb"] == 7
    # TMDB has no TVDB id: by the original title
    assert search(tmp_path, Tv({"La casa de papel": 9}), Tmdb(tv=[1], tvdb=None), "Haus des Geldes")[0]["tvdb"] == 9


def test_not_found_says_what_was_tried_and_where_it_is(tmp_path):
    res = search(tmp_path, Tv({}), Tmdb(movie=[3]), "Dark: Der Film")
    assert res["treffer"] == [] and "Dark" in res["versucht"] and "TMDB" in res["versucht"]
    assert "search_movies" in res["hinweis"]


def test_a_new_wish_while_a_notice_is_sent_does_not_break_the_round(tmp_path):
    fr, fs, radarr, sonarr, store = make(tmp_path)
    sent = []
    for i in (1, 2):
        store.track("radarr", i, f"Film {i}", 42).added_at = (utcnow() - timedelta(hours=5)).isoformat()

    async def send(chat_id, text, *a, **kw):
        sent.append(text)
        store.track("radarr", 100 + len(sent), "Neuer Film", 43)

    tr = Tracker(radarr, sonarr, store, send, 30, 30)
    asyncio.run(tr._check_no_release())
    assert [t for t in sent if "Film 1" in t] and [t for t in sent if "Film 2" in t]
