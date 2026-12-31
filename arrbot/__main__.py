import asyncio
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .bot.app import build_app
from .config import load_config
from .core.hub import Hub

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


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
    logging.getLogger("httpx").setLevel(logging.WARNING)  # hides the bot token in URLs


async def run(cfg) -> None:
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


def main() -> None:
    setup_logging()
    log = logging.getLogger("arrbot")
    log.info("arrbot startet …")
    try:
        cfg = load_config()
    except SystemExit as e:
        log.error("Konfigurationsfehler: %s", e)
        raise
    asyncio.run(run(cfg))


if __name__ == "__main__":
    main()
