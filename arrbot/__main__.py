"""Start: the services (hub), the web page and the Telegram bot in one process.

With the web page on, settings can change while it runs: the hub and the bot then restart, the web server stays."""

import asyncio
import contextlib
import dataclasses
import logging
import os
import signal
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .bot.app import build_app
from .config import WEB_ADMIN, load_config, web_on
from .core.db import Database
from .core.hub import Hub
from .core.rekey import rekey
from .core.settings import Settings

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
log = logging.getLogger("arrbot")


def setup_logging() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    # stdout: what "docker logs" and the Unraid log windows show.
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    # Additionally a file in the data folder (on Unraid e.g. /mnt/user/appdata/.../data/arrbot.log).
    try:
        path = Path(os.environ.get("DATA_DIR", "/data")) / "arrbot.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"))
    except OSError as e:
        print(f"Log-Datei nicht möglich: {e}", flush=True)
    logging.basicConfig(level=level, format=FORMAT, handlers=handlers, force=True)
    for name in ("httpx", "httpcore", "telegram"):  # hides the bot token in URLs and keys in headers
        logging.getLogger(name).setLevel(logging.WARNING)


async def run(cfg) -> None:
    """Only the Telegram bot, as before the web page (WEB=0)."""
    hub = Hub(cfg)
    app = build_app(hub)
    async with app:
        await app.post_init(app)
        await hub.start()
        await app.start()
        await app.updater.start_polling(allowed_updates=["message", "callback_query"])
        try:
            await asyncio.Event().wait()
        finally:
            await app.updater.stop()
            await app.stop()
            await hub.stop()


# ---- with the web page ------------------------------------------------------------------------------------------
async def telegram(hub: Hub, app, site) -> None:
    """The bot next to the web page: Telegram being unreachable or a wrong token must not stop the page."""
    from telegram.error import Conflict, InvalidToken, TelegramError

    def trouble(e: TelegramError) -> None:
        if isinstance(e, Conflict):
            site.telegram_error = "Ein zweites Programm benutzt denselben Bot (läuft der alte Container noch?). Nur eines von beiden bekommt die Nachrichten."
        log.warning("Telegram: %s", e)

    wait = 15
    while True:
        try:
            await app.initialize()
            await app.post_init(app)
            await app.start()
            await app.updater.start_polling(allowed_updates=["message", "callback_query"], error_callback=trouble)
            site.telegram_error = ""
            log.info("Telegram-Bot läuft")
            await asyncio.Event().wait()
        except InvalidToken:
            site.telegram_error = "Telegram nimmt den Token des Bots nicht an."
            log.error(site.telegram_error)
            return
        except TelegramError as e:
            site.telegram_error = f"Telegram antwortet nicht ({e}). Der Bot startet, sobald es wieder geht."
            log.warning("%s Nächster Versuch in %s s", site.telegram_error, wait)
            await _close(app)
        await asyncio.sleep(wait)
        wait = min(wait * 2, 600)


async def _close(app) -> None:
    for step in (app.updater.stop if app.updater and app.updater.running else None, app.stop if app.running else None, app.shutdown):
        if step:
            with contextlib.suppress(Exception):
                await step()


async def services(site, data_dir: str) -> None:
    """One life of the hub: until the settings change."""
    cfg = load_config({**site.settings.merged(), "DATA_DIR": data_dir}, lenient=True)
    level = site.settings.get("LOG_LEVEL").upper()
    logging.getLogger().setLevel(level if level in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO")
    before = site.db.get("admin_id")
    if before and cfg.admin_id == WEB_ADMIN:  # no Telegram id in the settings: the owner of the first account stays the admin
        cfg = dataclasses.replace(cfg, admin_id=before)
    if before == WEB_ADMIN and cfg.admin_id != WEB_ADMIN:  # the Telegram id came later
        site.moves.append((before, cfg.admin_id))
    while site.moves:
        site.db.close()
        old, new = site.moves.pop(0)
        try:
            await asyncio.to_thread(rekey, cfg.data_dir, old, new)
        finally:
            site.db = Database(cfg.data_dir)
        if old == cfg.admin_id:  # the admin connected Telegram
            cfg = dataclasses.replace(cfg, admin_id=new)
    site.db.set("admin_id", cfg.admin_id)
    for p in cfg.problems:
        log.warning("Einstellungen: %s", p)
    hub = Hub(cfg, site.db)
    bot = app = None
    site.telegram_error = ""
    try:
        if cfg.telegram_token and cfg.bot_on:
            app = build_app(hub)
        site.attach(hub)
        await hub.start()
        if app is not None:
            bot = asyncio.create_task(telegram(hub, app, site))
        site.start_error = ""
        await site.changed.wait()
    finally:
        site.hub = site.view = None
        if bot is not None:
            bot.cancel()
            await asyncio.gather(bot, return_exceptions=True)
            await _close(app)
        await hub.stop()


async def serve(data_dir: str, port: int) -> None:
    import uvicorn

    from .web.server import Site, create_app

    site = Site(Settings(data_dir), Database(data_dir))
    server = uvicorn.Server(uvicorn.Config(create_app(site), host="0.0.0.0", port=port, log_config=None, access_log=False,
                                           proxy_headers=False, server_header=False, timeout_graceful_shutdown=5))
    server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign] - handled here, the services end too
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, setattr, server, "should_exit", True)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: setattr(server, "should_exit", True))
    web = asyncio.create_task(server.serve())
    ended = asyncio.create_task(_ended(site, web))
    log.info("Webseite: http://<Adresse des Servers>:%s", port)
    try:
        while not web.done():
            site.changed.clear()
            try:
                await services(site, data_dir)
            except Exception as e:  # noqa: BLE001 - the page has to stay reachable to repair the settings
                log.exception("Dienste konnten nicht starten")
                site.start_error = f"{type(e).__name__}: {e}"
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(site.changed.wait(), 30)
    finally:
        server.should_exit = True
        ended.cancel()
        await asyncio.gather(web, ended, return_exceptions=True)
        site.db.close()


async def _ended(site, web: asyncio.Task) -> None:
    """The web server was told to stop (docker stop): the services stop too."""
    await asyncio.wait([web])
    site.changed.set()


def main() -> None:
    setup_logging()
    log.info("arrbot startet …")
    data_dir = os.environ.get("DATA_DIR", "/data")
    if web_on():
        try:
            port = int(os.environ.get("WEB_PORT") or 8765)
        except ValueError:
            raise SystemExit("WEB_PORT muss eine Zahl sein.") from None
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve(data_dir, port))
        return
    try:
        cfg = load_config()
    except SystemExit as e:
        log.error("Konfigurationsfehler: %s", e)
        raise
    asyncio.run(run(cfg))


if __name__ == "__main__":
    main()
