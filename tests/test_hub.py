"""The hub without Telegram: every schedule runs once against a fake household and reports no error."""

import asyncio

import pytest

from arrbot.core import cleanup, hub as hub_mod
from arrbot.core.state import utcnow
from arrbot.sources.plex import Account

from .fakeworld import FakeAI, FakeWorld, Phone, config

ADMIN, USER = 1, 2


def link_plex(hub):
    for uid, tok in ((ADMIN, "tok-admin"), (USER, "tok-lena")):
        hub.plex_store.save(Account(uid, tok, f"plex{uid}", "http://plex:32400", tok, "maschine", "Regal", utcnow().isoformat()))


@pytest.mark.parametrize("quiet", [True, False])
@pytest.mark.parametrize("disk", [50, 99999])
def test_every_job_runs_without_telegram(tmp_path, monkeypatch, quiet, disk):
    w = FakeWorld()
    w.install(monkeypatch)
    monkeypatch.setattr(hub_mod, "make_provider", lambda _c: FakeAI(lambda s, p: "[]"))

    async def run():
        hub, phone = hub_mod.Hub(config(tmp_path, quiet_admin=quiet, disk_warn_gb=disk)), Phone()
        hub.fronts.append(phone)
        link_plex(hub)
        hub.rules.add("watched", "all", 30)
        hub.rules.add("unwatched", "all", 100, low_space_gb=99999, auto=False)
        hub.profile_db.learn(ADMIN, "watched", "movie", "Nachtfähre (2021)", tmdb=13, year=2021, genres=[])
        hub.profile_db.learn(USER, "watched", "movie", "Nachtfähre (2021)", tmdb=13, year=2021, genres=[])
        hub.store.track("radarr", w.ids["Das letzte Stellwerk"], "Das letzte Stellwerk (2023)", USER)
        hub.store.track("sonarr", w.ids["Hafenlichter"], "Hafenlichter", ADMIN)
        w.start("radarr", w.movies[w.ids["Nordlicht"]], "Nordlicht.2024.German.1080p")
        await hub.start()
        await hub.clock.stop()  # only by hand from here
        for _ in range(2):
            for job in hub.clock.jobs.values():
                await hub.clock.fire(job)
                assert not job.error, f"{job.name}: {job.error}"
            w.step(100)
        assert phone.said and phone.boxes is not None
        said = "\n".join(t for _, t, _ in phone.said)
        assert ("Wenig Speicherplatz" in said) == (disk > 1000)
        assert "Nachtfähre" in said  # the cleanup rule asks
        assert not w.deleted  # nothing is deleted without a yes
        assert "Admin" in await hub.bot_info(ADMIN) or await hub.bot_info(ADMIN)
        assert "Radarr" in await hub.check_text()
        assert hub.monthly_text("2026-11")  # the job itself only speaks on the 1st
        await hub.stop()

    asyncio.run(run())


def test_automatic_rule_deletes_and_tells(tmp_path, monkeypatch):
    w = FakeWorld()
    w.install(monkeypatch)
    monkeypatch.setattr(hub_mod, "make_provider", lambda _c: FakeAI())

    async def run():
        hub, phone = hub_mod.Hub(config(tmp_path, quiet_admin=False)), Phone()
        hub.fronts.append(phone)
        link_plex(hub)
        hub.rules.add("watched", "movie", 60, auto=True)
        assert cleanup.render_rules(hub.rules.rules())
        await hub.cleanup_job()
        assert {t for _, t in w.deleted} == {"Nachtfähre", "Der Leuchtturmwärter"}  # Windstille: seen 41 days ago
        assert "Gelöscht: 2 Titel" in phone.said[-1][1]
        await hub.stop()

    asyncio.run(run())
