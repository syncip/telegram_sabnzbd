"""📶 Progress bars that fill up by themselves (offline)."""

import asyncio
from datetime import timedelta
from zoneinfo import ZoneInfo

from telegram.error import BadRequest, RetryAfter

from arrbot.bot import live
from arrbot.core import downloads
from arrbot.sources.sabnzbd import SabQueue, SabSlot
from arrbot.core.state import Store, utcnow

from .test_bot import make

TZ = ZoneInfo("Europe/Berlin")


def slot(nzo, pct, status="Downloading", pos=0, mb=1000.0):
    return SabSlot(nzo, nzo, status, pct, mb, mb * (100 - pct) / 100, timedelta(minutes=10 * (pos + 1)), pos)


class Screen:
    """What the user sees: message id -> text."""

    def __init__(self, tmp_path):
        self.fr, self.fs, self.radarr, self.sonarr, self.store = make(tmp_path)
        self.slots, self.msgs, self.edits, self.fail = [], {}, 0, None
        self.live = live.Live(self.store, self.send, self.edit, self.delete, self.snap, self.view)

    async def send(self, chat, text, markup=None):
        self.msgs[len(self.msgs) + 1] = text
        return len(self.msgs)

    async def edit(self, chat, msg, text, markup=None):
        if self.fail:
            raise self.fail
        self.edits += 1
        self.msgs[msg] = text

    async def delete(self, chat, msg):
        self.msgs[msg] = None

    async def snap(self):
        q = SabQueue(False, 20480, {s.nzo_id: s for s in self.slots})
        return await downloads.collect(self.radarr, self.sonarr, self.store, q, True, TZ)

    async def view(self, viewer, show_all, fin, q, snap, running):
        return downloads.render(snap, viewer, show_all, str, TZ, show_finished=fin, query=q, live=running), None

    def tick(self):
        asyncio.run(self.live.tick())


def test_movie_bar_fills_up_until_done(tmp_path):
    s = Screen(tmp_path)
    t = s.store.track("radarr", 7, "Dune (2021)", 42)
    t.grabbed = True
    s.fr.queue = [{"id": 1, "movieId": 7, "downloadId": "a", "status": "downloading", "size": 10, "sizeleft": 10}]
    asyncio.run(s.live.start(t, 42, "⬇️ Download gestartet: Dune (2021)\nBluray-1080p, NZBgeek\n⏱ fertig ca. 21:00"))
    assert "Bluray-1080p" in s.msgs[1] and "21:00" not in s.msgs[1] and "⬜" * 10 in s.msgs[1]
    s.slots = [slot("a", 42)]
    s.tick()
    assert "🟩" * 4 + "⬜" * 6 + " 42 %" in s.msgs[1] and "20,0 MB/s" in s.msgs[1] and "fertig ca." in s.msgs[1]
    n = s.edits
    s.tick()
    assert s.edits == n  # nothing new: no edit
    s.live = live.Live(Store(str(tmp_path)), s.send, s.edit, s.delete, s.snap, s.view)  # restart
    s.store = s.live.store
    t = s.store.state.tracked["radarr:7"]
    s.slots, s.fr.queue = [], []
    s.live.items[0]["pct"] = 99
    s.tick()
    assert "entpackt" in s.msgs[1]
    s.store.finish(t, t.title)
    del s.store.state.tracked["radarr:7"]
    s.tick()
    assert s.msgs[1] == "<b>✅ Fertig: Dune (2021)</b>\n" + "🟩" * 10 + " 100 %" and s.live.items == []


def test_series_is_one_bar_counted_by_episodes(tmp_path):
    s = Screen(tmp_path)
    t = s.store.track("sonarr", 3, "Dark", 42)
    t.job = {"grabbed": [f"S01E{n:02d}" for n in range(1, 11)], "imported": ["S01E01", "S01E02"]}
    s.fs.queue = [{"id": n, "seriesId": 3, "downloadId": f"d{n}", "status": "queued", "size": 9, "sizeleft": 9,
                   "series": {"title": "Dark"}, "episode": {"seasonNumber": 1, "episodeNumber": n}} for n in range(3, 11)]
    s.slots = [slot("d3", 50)] + [slot(f"d{n}", 0, "Queued", n - 3) for n in range(4, 11)]
    text = downloads.render(asyncio.run(s.snap()), 42, False, str, TZ)
    assert text.count("Dark") == 1 and "25 %" in text and "2 von 10 Folgen fertig" in text
    assert "noch 1 h 20 min" in text  # the last one decides


def test_overview_updates_itself_and_stops(tmp_path):
    s = Screen(tmp_path)
    s.store.track("radarr", 7, "Dune", 42).grabbed = True
    s.fr.queue = [{"id": 1, "movieId": 7, "downloadId": "a", "status": "downloading", "size": 10, "sizeleft": 10,
                   "movie": {"title": "Dune"}}]
    s.slots = [slot("a", 10)]
    s.msgs[1] = ""
    s.live.watch_view(42, 1, 42, False, False, None, "")
    s.tick()
    assert "10 %" in s.msgs[1] and "läuft von selbst weiter" in s.msgs[1]
    s.fr.queue, s.slots = [], []
    s.tick()
    assert "läuft von selbst" not in s.msgs[1] and s.live.items == []


def test_deleted_message_and_telegram_limit(tmp_path):
    s = Screen(tmp_path)
    t = s.store.track("radarr", 7, "Dune", 42)
    s.fr.queue = [{"id": 1, "movieId": 7, "downloadId": "a", "status": "downloading", "size": 10, "sizeleft": 10}]
    asyncio.run(s.live.start(t, 42, "⬇️ Download gestartet: Dune"))
    asyncio.run(s.live.start(t, 42, "⬇️ Download gestartet: Dune"))
    assert s.msgs[1] is None and len(s.live.items) == 1  # one bar per title
    s.slots, s.fail = [slot("a", 30)], RetryAfter(60)
    s.tick()
    assert len(s.live.items) == 1 and s.live._quiet_until > utcnow()
    s.live._quiet_until, s.fail = utcnow(), BadRequest("Message to edit not found")
    s.tick()
    assert s.live.items == []


def test_long_overview_keeps_its_tags(tmp_path):
    snap = downloads.Snapshot([], [(f"Titel {n} " + "x" * 80, [42]) for n in range(9)],
                              [{"title": "y" * 600, "chat_ids": [42], "at": utcnow().isoformat()}] * 9)
    text = downloads.render(snap, 42, False, str, TZ)
    assert len(text) <= 4096 and text.endswith("</i>") and text.count("<i>") == text.count("</i>")
