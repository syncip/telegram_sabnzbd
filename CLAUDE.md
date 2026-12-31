# arrbot / Medienzentrale – map for editing

Web page and Telegram bot (German UI) for Radarr, Sonarr, Chaptarr, SABnzbd, TMDB, Plex, Jellyfin. One process, one container.
Python 3, FastAPI + Jinja + htmx (no Node, no build step), python-telegram-bot, Docker on Unraid,
image `ghcr.io/syncip/telegram_sabnzbd`. Code and comments in English, everything the user sees in German.

**Saving tokens:** do not read whole files. Find the place with Grep (names below, or `# ---- ` section markers),
then Read only that range. Every module's first docstring line says what it does.

## Checks (run before saying "done")

```
.venv/Scripts/python -m pyflakes arrbot tests && .venv/Scripts/python -m pytest -q
grep -nE '(KEY|TOKEN|ID): "[^"]+' docker-compose.yml   # only PUID/PGID may match
```

## Rules

- Commit and push only when the user says so ("Ja, pushen"). Never `--no-verify`. No secrets (`.env`, compose keys).
- Each release: bump `__version__` and add a `CHANGES` entry in `arrbot/version.py`, update `README.md`.
- Bigger edits: a Python patch script in the scratchpad with `assert old in s; s.replace(old, new, 1)`.
- Texts the bot sends from flows/buttons are plain text (no HTML) unless sent with `ParseMode.HTML`.

## Unraid store (Community Apps)

`templates/medienzentrale.xml` (the listing, read again from `main` by Unraid), `ca_profile.xml` (who submits; must stay in the root),
pictures in `unraid/`. Rules: https://ca.unraid.net/submit/help. New container port, path or variable: add a `Config` there too.

## Layers

`arrbot/core/` (services, schedules, data; knows neither Telegram nor web) · `arrbot/sources/` (HTTP clients) · `arrbot/ai/`
(models, tools) · `arrbot/bot/` (Telegram) · `arrbot/web/` (page). `core/hub.py` `Hub` holds everything and runs the schedules; it
talks to people through a `Front` (`bot/app.py`, `web/front.py`). File names in the tables below are unique, so Glob `**/<name>`.
JSON stores plus `data/profiles.db` (as before) and `data/zentrale.db` (`core/db.py`: logins, messages, indexers, comparison).

## Web page

| Area | Files |
|---|---|
| App, login check, CSRF, `Ctx` (`page`, `html`, `note`, `form`), `NAV`, `Site` (outlives the hub) | `web/server.py` |
| Login, invitations, own account, linking Plex/Jellyfin | `web/account.py`, `core/accounts.py` |
| Overview, wishes, library, title page, downloads, calendar, posters | `web/pages.py`, view data `core/overview.py` |
| Wishes: many at once (search, delete), check "still open?" (seasons asked for: `Store.seasons_asked`) | `web/wuensche.py`, `core/wishcheck.py` |
| New wish (AI fills the fields); best + lowest quality (`floor`: stands in the profile's name, the autopilot reads it there) | `web/neu.py`, `ai/understand.py`, `core/profilepick.py`, `core/qprofiles.py` |
| Users, settings, connection tests | `web/admin.py`, `web/probe.py`, `core/settings.py` |
| Indexers, limits, reserve, direct search; counting proxy | `web/indexer.py`, `core/indexers.py`; `web/zaehler.py` |
| Comparison with Plex/Jellyfin, swapping files | `web/abgleich.py`, `core/compare.py`, `core/servers.py` |
| After an import: to be seen in Plex/Jellyfin? else read that one folder; learned folder pairs | `core/arrival.py`, `Hub.on_imported`, `Hub.read_folder` |
| Duplicates: finding, wish for all (`misses` = musts, `goal` = what "best" means, `rank`, `reason`), choosing, deleting, books | `core/dupes.py`, `web/doppelt.py`, `core/tidy.py` (`scan`) |
| Slow work in the background, the old result is shown meanwhile (`Hub.report`, `Hub.twice`, `Hub.condition`) | `core/later.py` |
| Condition: what is wrong, advice, links, repair (`Point`, `look`, `repair`); reports and approval rules | `core/condition.py`, `web/zustand.py` |
| Links to Radarr, Sonarr, Plex, TMDB … (`base`: Docker name → this machine, `LINKS` wins) | `web/links.py` |
| Own preferences (taste, digest, quiet, watches) | `web/vorlieben.py` |
| Tidying up: lists, protection (`lock`), duplicates, rule sentences | `web/aufraeumen.py`, `core/tidy.py`, `core/cleanup.py`, `Hub.locked`, `Hub.cleanup_apply` |
| Messages and their buttons on the page | `web/front.py` |

- A new page: route module with `router`, register it in `server.py` (`for part in …`), `NAV`, templates, `ADMIN_PAGES` in `tests/test_web.py`.
- htmx: `body` sets `hx-target="#hinweis"`. Everything that refreshes itself needs `hx-target="this"`. `Ctx.note(…, refresh="neu")`
  fires `neu` on `body`. Ticks in `#liste` survive a refresh; `data-los` on a form keeps half-typed input (`static/app.js`).
- A new setting: `Field` in `core/settings.py` (`more=True` = folded away), read it in `config.load_config`, add it to `docker-compose.yml`;
  `tests/test_settings.py` checks that all three agree. Services: test in `web/probe.py`, runs while typing and before saving.
- The first account is the admin: its id is `admin_id` in `data/zentrale.db`. Telegram is connected by a link (`Site.telegram_code`,
  `Site.link_telegram`, `on_link` in `bot/app.py`), then `core/rekey.py` moves the user to the Telegram id during a restart.
- No inline scripts (CSP); behaviour goes into `static/app.js` through `data-*`.
- Nothing is deleted that was not in a list before; protections are checked again right before deleting.
- Look at it: `python -m tests.demo` (invented household, `tests/fakeworld.py`); `python -m tests.demo 8766 leer` = first start.

## Where things live

| Area | Files |
|---|---|
| AI loop, system prompt (tool hints per sentence type) | `agent.py` (`SYSTEM_PROMPT`), `llm.py` (providers) |
| Which tools the AI gets per message (keywords) | `toolgroups.py` (`GROUPS`; all `admin_*` only via the `admin` group) |
| Tool descriptions/schemas the AI sees | `toolspecs.py` (`build_specs`, `build_admin_specs`) |
| ToolRunner core: rights (`may`, `ADMIN_ONLY`, `TOOL_PERMS`, `owner_ok`), `run`, flows (`_advance`, `_choose`), add/search/remove/pause | `tools.py` |
| Tool code by theme (mixins of ToolRunner, `self` = ToolRunner) | `tools_media.py`, `tools_admin.py`, `tools_discover.py`, `tools_german.py`, `tools_books.py` |
| Flow/Offer/Step/View/Final/Candidate, constants, small helpers | `tooltypes.py` (re-exported by `tools.py`) |
| Telegram handlers, buttons | `bot/app.py` – one `build_app()`; handlers share its locals, so it stays one function |
| Users, roles, limits (AI + titles), rights | `users.py`; limit advice `limitadvice.py` |
| Downloads tracking + notices | `tracker.py`, `state.py`, `notify.py`, `downloads.py`, `diagnose.py`, `langpick.py` |
| 📶 Progress bars that update themselves (start card, /downloads view; `State.live`) | `live.py`; bars in `downloads.py` (`fill`, `combine`); wired in `bot/app.py` (`---- 📶 progress bars`) |
| 🤝 Promises: every wish ends in a message (`Tracked.promised`), wording | `tooltypes.promise()`, `tracker._notify`, `autopilot._keep_word`; AI guard `agent.empty_promise` |
| 🤖 Autopilot: retries, own release choice, stuck imports, books (`round`, `_step`, `heal`, `book`) | `autopilot.py`; wired in `bot/app.py` (`---- 🤖 autopilot`) |
| 🗺 Direct indexer search and release-name matching | `newznab.py` |
| 🤫 Quiet admin notices (daily overview) | `inbox.py`; `tell_admins(key=…)` in `bot/app.py`: with key = not urgent |
| Library / cleanup / duplicates / watched questions | `media.py`, `mediamgr.py`, `cleanup.py`, `dupes.py`, `watchask.py` |
| German audio | `german.py`, `manage.py`, `listen.py`, `watch.py` |
| Suggestions & taste | `recommend.py`, `profiles.py`, `together.py`, `wishlist.py`, `tmdb.py` |
| Books (Chaptarr, file into chat, pending in data/books.json, format per chat + Calibre convert, suggestions) | `chaptarr.py`, `books.py`, `tools_books.py` |
| Book lists (Open Library: new releases, trending) | `booklists.py` |
| Chaptarr like Radarr/Sonarr | `health.run_checks(chaptarr=)`, `arr_services` in `bot/app.py`, `downloads.collect(chaptarr=)`, `extras.disks` |

## bot/app.py sections (Grep the marker `# ---- <name>`)

search done (why nothing loaded, language offer) · autopilot · 📶 progress bars · chat log · mute · conversation (`respond`, `busy_with`,
`deliver_outbox`) · button flows (`show_flow`, `on_flow_button`, `on_notice_button`, `on_lang_pick`) · downloads
overview · statistics and API check · admin overview and user card · approvals · cleanup rules · activity · media
check · calendar and disk space · Plex · jobs (`*_job` live in `core/hub.py`) · user
profile · access requests and user management (`/limit`) · commands · misc (handler registration).

Button callback prefixes: `f:` flow, `o:` offer, `rt:` rating, `n:` no-release notice (`n:lg:` language),
`d:` downloads, `u:` users, `s:` stats, `p:` profile, `x:` Plex, `m:` media, `a:` activity, `c:` cleanup,
`r:` approvals, `g:` admin, `h:` health, `nt:` notify settings.

## Adding a tool (checklist)

1. Spec in `toolspecs.py` (admin tools: name starts with `admin_`, in `build_admin_specs`).
2. `async def _t_<name>(self, chat_id, ...) -> Final` in the fitting mixin (return `Final("")` and push a
   `Flow`/`View` into `self._outbox` for button answers).
3. Users may use it? Otherwise it is admin-only by the `admin_` prefix or `ADMIN_ONLY`; per-user rights: `TOOL_PERMS`.
4. Not `admin_*`: add it to a group in `toolgroups.py` (unknown tools are always sent – costs tokens).
5. A line in `SYSTEM_PROMPT` if the AI must pick it for certain sentences.
6. Button flow: new `stage`, a branch in `ToolRunner._choose`, a rule in `owner_ok`.
7. Test in `tests/` (fakes for Radarr/Sonarr/Plex; see `tests/test_watchask.py`, `tests/test_mediamgr.py`).
