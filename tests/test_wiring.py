"""The real build_app with fake services: autopilot, quiet admin notices and their buttons work together (offline)."""

import asyncio
from types import SimpleNamespace

import httpx
from telegram.ext import ExtBot

from arrbot.bot.app import build_app
from arrbot.core import health, hub as hub_mod
from arrbot.config import ArrConfig, Config, LLMConfig
from arrbot.ai.llm import Turn
from arrbot.sources.newznab import Newznab
from arrbot.sources.sabnzbd import SABnzbd
from arrbot.core.state import utcnow

from .test_autopilot import World, rel

ADMIN, USER = 1, 2


def test_wish_and_admin_notices_end_to_end(tmp_path, monkeypatch):
    w, sent, T = World(), [], httpx.MockTransport

    async def send_message(self, chat_id, text, **kw):
        sent.append((chat_id, text, kw.get("reply_markup")))
        return SimpleNamespace(message_id=len(sent))

    async def edit_message_text(self, text, chat_id, message_id, **kw):
        edited.append((chat_id, message_id, text))

    async def nop(self, *a, **kw):
        return True

    edited = []
    monkeypatch.setattr(ExtBot, "edit_message_text", edit_message_text)
    monkeypatch.setattr(ExtBot, "send_message", send_message)
    monkeypatch.setattr(ExtBot, "set_my_commands", nop)
    for name in ("Radarr", "Sonarr"):
        real = getattr(hub_mod, name)
        monkeypatch.setattr(hub_mod, name, lambda c, real=real: real(c, transport=T(w.arr)))
    monkeypatch.setattr(hub_mod, "SABnzbd", lambda u, k: SABnzbd(u, k, transport=T(w.sab)))
    monkeypatch.setattr("arrbot.sources.newznab.Newznab", lambda u, k: Newznab(u, k, transport=T(w.indexer)))

    class LLM:
        name, model = "openai", "gpt-6-luna"

        async def complete(self, system, history, tools):
            assert "Welle.Die.Gansel" in history[0].text and tools == []
            return Turn("assistant", text="[1]", usage={"input": 100, "output": 5})

    monkeypatch.setattr(hub_mod, "make_provider", lambda _c: LLM())
    cfg = Config("1:x", ADMIN, {USER}, LLMConfig("openai", "gpt-6-luna", "k"), ArrConfig("http://r", "k"),
                 ArrConfig("http://s", "k"), data_dir=str(tmp_path), sabnzbd_url="http://sab", sabnzbd_api_key="k",
                 indexer_url="http://ix", indexer_api_key="geheim", update_repo="")

    async def run():
        hub = hub_mod.Hub(cfg)
        app = build_app(hub)
        await app.post_init(app)
        await hub.start()
        jobs = hub.clock.jobs
        assert {"autopilot", "nachholen", "tagesueberblick", "ueberwachung"} <= set(jobs)
        pilot, store = hub.pilot, hub.store

        async def step():
            t.next_try = utcnow().isoformat()
            hub.indexer._cache.clear()  # half an hour later
            await hub.clock.fire(jobs["autopilot"])

        # only English: the requester is asked once, the admin hears nothing
        w.releases = [rel("The.Wave.2008.1080p", langs=("English",), why=["Language is not wanted"])]
        t = store.track("radarr", 7, "Die Welle (2008)", USER)
        await step()
        await step()
        assert [c for c, _, _ in sent] == [USER] and "gerade nur auf Englisch" in sent[0][1]
        assert store.state.tracked["radarr:7"].promised == []
        labels = [b.text for row in sent[0][2].inline_keyboard for b in row]
        assert labels == ["⬇️ Auf Englisch laden", "👍 Okay"]  # deleting is for admins

        # the indexer has it under an odd name: the AI recognises it, SABnzbd gets it
        w.nzbs = {"search": [("Welle.Die.Gansel.German.1080p-A", "a", 9 * 2**30, 2040)]}
        await step()
        assert len(w.added) == 1 and "Download gestartet" in sent[-1][1] and len(sent) == 2

        # its message has a bar that fills up, and so has /downloads
        w.slots = [{"nzo_id": "nzo1", "status": "Downloading", "percentage": "30", "mb": "9000", "mbleft": "6300",
                    "timeleft": "0:05:00", "index": 0}]
        await hub.clock.fire(jobs["fortschritt"])
        assert edited[-1][:2] == (USER, 2) and "🟩🟩🟩⬜" in edited[-1][2] and "30 %" in edited[-1][2]
        cmds = [h for g in app.handlers.values() for h in g]
        show = next(h for h in cmds if "downloads" in getattr(h, "commands", ()))
        await show.callback(SimpleNamespace(effective_chat=SimpleNamespace(id=USER),
                                            effective_user=SimpleNamespace(id=USER)), None)
        assert "Die Welle" in sent[-1][1] and "30 %" in sent[-1][1] and "läuft von selbst weiter" in sent[-1][1]
        w.slots[0].update(percentage="80", mbleft="1800")
        await hub.clock.fire(jobs["fortschritt"])
        assert {e[1] for e in edited if "80 %" in e[2]} == {2, 3}
        sent.pop()

        # done searching, nothing loaded: the wish is due at once
        await pilot.radarr.on_search_done(USER, "MoviesSearch", {"movieIds": [7]},
                                          {"status": "completed", "message": "0 reports downloaded."})
        assert t.next_try <= utcnow().isoformat()

        # admin: a short outage and small services stay quiet, Radarr away for half an hour does not
        bad = {"Radarr", "TMDB"}

        async def checks(**_):
            return [health.Check(n, n not in bad, "weg") for n in ("Radarr", "TMDB")]

        monkeypatch.setattr(health, "run_checks", checks)
        for _ in range(5):
            await hub.clock.fire(jobs["ueberwachung"])
        assert len(sent) == 2
        await hub.clock.fire(jobs["ueberwachung"])
        assert sent[-1][0] == ADMIN and "Radarr ist nicht erreichbar" in sent[-1][1] and len(sent) == 3
        await hub.clock.fire(jobs["tagesueberblick"])
        assert "TMDB ist nicht erreichbar" in sent[-1][1] and len(sent) == 4
        await hub.clock.fire(jobs["tagesueberblick"])
        assert len(sent) == 4  # nothing new: no message

        # /meldungen switches it
        handlers = [h for g in app.handlers.values() for h in g]
        cmd = next(h for h in handlers if "meldungen" in getattr(h, "commands", ()))
        await cmd.callback(SimpleNamespace(effective_chat=SimpleNamespace(id=ADMIN)), None)
        assert "Ruhe-Modus" in sent[-1][1] and sent[-1][2].inline_keyboard[-1][0].callback_data == "nt:quiet"
        await cmd.callback(SimpleNamespace(effective_chat=SimpleNamespace(id=USER)), None)
        assert "Admin" not in sent[-1][1]
        await hub.stop()

    asyncio.run(run())
