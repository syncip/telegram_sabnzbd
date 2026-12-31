"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class _Env:
    """Settings by name. lenient (with the web page on): what is missing or wrong becomes a note for the setup page
    instead of ending the program."""

    def __init__(self, values: Mapping[str, str], lenient: bool):
        self.values, self.lenient, self.problems, self.gaps = values, lenient, [], []

    def __call__(self, name: str, default: str | None = None, required: bool = False) -> str | None:
        value = self.values.get(name, default)
        if value is not None:
            value = value.strip()
        if required and not value:
            self.fail(f"Umgebungsvariable {name} fehlt (in docker-compose.yml unter environment eintragen).")
        return value or None

    def number(self, name: str, default: int) -> int:
        raw = self(name, str(default)) or str(default)
        try:
            return int(raw)
        except ValueError:
            self.fail(f"{name} muss eine Zahl sein, nicht {raw!r}.")
            return default

    def fail(self, text: str) -> None:
        if not self.lenient:
            raise SystemExit(text)
        self.problems.append(text)

    def gap(self, text: str, friendly: str) -> None:
        """Something is not set up yet: the web page says it in its own words and still saves everything else."""
        if not self.lenient:
            raise SystemExit(text)
        self.gaps.append(friendly)


def _int_list(raw: str | None) -> set[int]:
    if not raw:
        return set()
    return {int(x) for x in raw.replace(";", ",").split(",") if x.strip()}


@dataclass
class ArrConfig:
    url: str
    api_key: str
    root_folder: str | None = None
    quality_profile: str | None = None


@dataclass
class LLMConfig:
    provider: str  # gemini | anthropic | openai
    model: str
    api_key: str | None
    base_url: str | None = None
    reasoning: str = ""  # OpenAI thinking models: none | low | medium | high; "" = model default
    max_output: int = 0  # cap for one answer; 0 = the normal small cap
    api: str = ""  # OpenAI: responses | chat; "" = Responses for OpenAI itself, Chat for other servers


@dataclass
class Config:
    telegram_token: str
    admin_id: int
    allowed_users: set[int]
    llm: LLMConfig
    radarr: ArrConfig | None
    sonarr: ArrConfig | None
    poll_interval: int = 60
    no_release_minutes: int = 30
    track_days: int = 30
    history_idle_minutes: int = 30
    max_history_messages: int = 16
    minimum_availability: str = "released"
    quality_prompt_seconds: int = 60
    data_dir: str = "/data"
    sabnzbd_url: str | None = None
    sabnzbd_api_key: str | None = None
    timezone: str = "Europe/Berlin"
    tmdb_api_key: str | None = None
    plex_url: str | None = None  # optional: local address of the Plex server, e.g. http://192.168.1.10:32400
    disk_warn_gb: int = 50  # warn admins below this much free space; 0 = off
    unwatched_days: int = 180  # media check: "on the server for a long time" means this many days
    media_paths: str | None = None  # 🎧 listening: "/tv=/media/tv;/movies=/media/movies" (Sonarr path = bot path)
    links: str | None = None  # "radarr=https://…;sonarr=…": how a browser reaches them, if not by the same machine name
    listen_api_key: str | None = None  # 🎧 listening: OpenAI key; empty = the AI key if the AI is OpenAI
    site_hours: int = 6  # watched websites: look this often; 0 = off
    monitor_minutes: int = 5  # check Radarr/Sonarr/SABnzbd/TMDB/Plex this often, tell admins on outage; 0 = off
    update_repo: str = "syncip/telegram_sabnzbd"  # GitHub repo for the update check; empty = off
    update_token: str | None = None  # read-only GitHub token, only for a private repo
    spam_check: bool = True  # block spammers as a precaution, warn on overuse
    recipe_reasoning: str = ""
    recipe_model: str = ""
    chaptarr: ArrConfig | None = None  # 📚 books (ebooks) via Chaptarr
    book_paths: str | None = None  # "chaptarr path=bot path;…" where the bot finds the book files
    book_max_mb: int = 50  # Telegram bots may send files up to 50 MB  # model that builds new tools for admins; empty = a stronger one of the same provider
    autopilot: bool = True  # 🤖 stay on wishes without asking; off = ask and report as before
    quiet_admin: bool = True  # admin notices once a day, only what the bot cannot solve
    indexer_url: str | None = None  # 🗺 direct search on a Newznab indexer (Treasure Maps …)
    indexer_api_key: str | None = None
    jellyfin_url: str | None = None
    jellyfin_api_key: str | None = None
    # 🤖 Autopilot: minutes between the tries (the last one repeats); after 30 tries only every … days
    search_plan: list[int] = field(default_factory=lambda: [30, 120, 360, 720, 1440])
    search_rare_days: int = 3
    bot_on: bool = True  # the Telegram bot runs too (needs a token)
    web_url: str = ""  # address of the web page as the users open it, for links in messages
    problems: list[str] = field(default_factory=list)  # what is wrong (web page on)
    gaps: list[str] = field(default_factory=list)  # what is not set up yet


RECIPE_MODELS = {"openai": "gpt-6.1-terra"}  # others: the configured model
# Think a little: enough for picking tools, cheap. (Over Chat Completions gpt-6-luna allows tools only
# with "none" – the bot then switches by itself.)
REASONING_DEFAULT = {"openai": "low"}
RECIPE_REASONING_DEFAULT = {"openai": "low"}
DEFAULT_MODELS = {
    "gemini": "gemini-flash-latest",
    "anthropic": "claude-opus-5-5",
    "openai": "gpt-6-luna",
}

KEY_VARS = {
    "gemini": "GEMINI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}


WEB_ADMIN = 9_000_000_000_000_000  # uid of an admin without Telegram; other web-only users come after it


def on(raw: str | None) -> bool:
    return (raw or "1").strip().lower() not in ("0", "false", "nein", "aus", "off", "no")


def web_on(env: Mapping[str, str] | None = None) -> bool:
    return on((os.environ if env is None else env).get("WEB"))


def parse_plan(raw: str | None) -> list[int]:
    """"30 Min, 2 Std, 1 Tag" -> [30, 120, 1440]. A bare number is minutes. ValueError if there is anything else."""
    out = []
    for part in (raw or "").replace(";", ",").split(","):
        if not part.strip():
            continue
        m = re.fullmatch(r"\s*(\d+)\s*(m|min|minuten?|h|std\.?|stunden?|d|tage?)?\s*", part, re.I)
        if not m:
            raise ValueError(f"„{part.strip()}“ verstehe ich nicht. Beispiel: 30 Min, 2 Std, 6 Std, 24 Std")
        unit = (m[2] or "m").lower()[0]
        out.append(int(m[1]) * {"m": 1, "h": 60, "s": 60}.get(unit, 1440))
    if any(x < 10 for x in out):
        raise ValueError("Kürzer als 10 Minuten geht nicht, sonst sperren die Indexer.")
    return out or [30, 120, 360, 720, 1440]


def load_config(env: Mapping[str, str] | None = None, lenient: bool = False) -> Config:
    """env: the merged settings (web page over environment variables); default: the environment alone."""
    _env = _Env(os.environ if env is None else env, lenient)
    provider = (_env("LLM_PROVIDER", "gemini") or "gemini").lower()
    if provider not in DEFAULT_MODELS:
        _env.fail(f"LLM_PROVIDER muss gemini, anthropic oder openai sein, nicht {provider!r}.")
        provider = "gemini"

    api_key = _env("LLM_API_KEY") or _env(KEY_VARS[provider])
    base_url = _env("LLM_BASE_URL")
    if not api_key and not (provider == "openai" and base_url):
        # OpenAI-compatible local servers (Ollama, LM Studio) often need no key.
        _env.gap(f"API-Key fehlt: setze LLM_API_KEY oder {KEY_VARS[provider]}.",
                 "Noch ohne KI: Titel lassen sich suchen und wünschen, freie Sätze und Vorschläge erst mit einem Schlüssel.")

    llm = LLMConfig(
        provider=provider,
        model=_env("LLM_MODEL") or DEFAULT_MODELS[provider],
        api_key=api_key,
        base_url=base_url,
        reasoning=(_env("LLM_REASONING") or REASONING_DEFAULT.get(provider, "")).lower(),
        api=(_env("LLM_API") or "").lower(),
    )

    def arr(prefix: str) -> ArrConfig | None:
        url = _env(f"{prefix}_URL")
        key = _env(f"{prefix}_API_KEY")
        if not url or not key:
            return None
        return ArrConfig(
            url=url.rstrip("/"),
            api_key=key,
            root_folder=_env(f"{prefix}_ROOT_FOLDER"),
            quality_profile=_env(f"{prefix}_QUALITY_PROFILE"),
        )

    radarr, sonarr = arr("RADARR"), arr("SONARR")
    if not radarr and not sonarr:
        _env.gap("Mindestens RADARR_URL/RADARR_API_KEY oder SONARR_URL/SONARR_API_KEY setzen.",
                 "Radarr und Sonarr sind noch nicht verbunden. Trag mindestens eines von beiden ein.")

    try:
        allowed = _int_list(_env("ALLOWED_USER_IDS"))
    except ValueError:
        _env.fail("ALLOWED_USER_IDS: nur Telegram-IDs (Zahlen), mit Komma getrennt.")
        allowed = set()
    admin_raw = _env("ADMIN_USER_ID")
    if admin_raw and not admin_raw.isdigit():
        _env.fail("ADMIN_USER_ID muss deine Telegram-ID sein (eine Zahl).")
        admin_raw = None
    if admin_raw:
        admin_id = int(admin_raw)
    elif len(allowed) == 1:
        admin_id = next(iter(allowed))  # older setups: the single allowed user becomes admin
    else:
        admin_id = WEB_ADMIN  # with the web page: whoever creates the first account (see __main__.services)
        if not lenient:
            _env.fail("ADMIN_USER_ID fehlt. Trag deine Telegram-ID ein (z. B. über @userinfobot herausfinden). "
                      "Weitere Nutzer gibst du dann im Bot frei.")

    sab_url, sab_key = _env("SABNZBD_URL"), _env("SABNZBD_API_KEY")
    if bool(sab_url) != bool(sab_key):
        if sab_key or not lenient:  # the address alone is only the default of docker-compose.yml
            _env.fail("Für SABnzbd bitte SABNZBD_URL und SABNZBD_API_KEY beide setzen (oder beide leer).")
        sab_url = sab_key = None

    autopilot = on(_env("AUTOPILOT"))
    ix_url, ix_key = _env("INDEXER_URL"), _env("INDEXER_API_KEY")
    if bool(ix_url) != bool(ix_key):
        _env.fail("Für die Direktsuche bitte INDEXER_URL und INDEXER_API_KEY beide setzen (oder beide leer).")
        ix_url = ix_key = None
    if ix_url and not ix_url.startswith(("http://", "https://")):
        ix_url = "https://" + ix_url

    try:
        plan = parse_plan(_env("SEARCH_PLAN"))
    except ValueError as e:
        _env.fail(f"SEARCH_PLAN: {e}")
        plan = parse_plan(None)
    tz = _env("TZ", "Europe/Berlin") or "Europe/Berlin"
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        _env.fail(f"Zeitzone {tz!r} gibt es nicht. Beispiel: Europe/Berlin")
        tz = "Europe/Berlin"

    return Config(
        autopilot=autopilot,
        quiet_admin=(_env("ADMIN_NOTICES", "ruhig") or "ruhig").lower() not in ("alles", "alle", "all", "sofort"),
        indexer_url=ix_url,
        indexer_api_key=ix_key,
        telegram_token=_env("TELEGRAM_BOT_TOKEN", required=not lenient) or "",
        admin_id=admin_id,
        allowed_users=allowed,
        sabnzbd_url=sab_url,
        sabnzbd_api_key=sab_key,
        timezone=tz,
        tmdb_api_key=_env("TMDB_API_KEY"),
        plex_url=_env("PLEX_URL"),
        jellyfin_url=(_env("JELLYFIN_URL") or "").rstrip("/") or None,
        jellyfin_api_key=_env("JELLYFIN_API_KEY"),
        disk_warn_gb=_env.number("DISK_WARN_GB", 50),
        unwatched_days=_env.number("UNWATCHED_DAYS", 180),
        media_paths=_env("MEDIA_PATHS"),
        links=_env("LINKS"),
        listen_api_key=_env("LISTEN_API_KEY") or (llm.api_key if llm.provider == "openai" else None),
        site_hours=_env.number("SITE_CHECK_HOURS", 6),
        monitor_minutes=_env.number("MONITOR_MINUTES", 5),
        update_repo=_env("UPDATE_REPO", "syncip/telegram_sabnzbd") or "",  # type: ignore[arg-type]
        update_token=_env("UPDATE_TOKEN"),
        spam_check=on(_env("SPAM_CHECK")),
        recipe_reasoning=(_env("RECIPE_REASONING") or RECIPE_REASONING_DEFAULT.get(llm.provider, "")).lower(),
        recipe_model=_env("RECIPE_MODEL") or RECIPE_MODELS.get(llm.provider, llm.model),
        chaptarr=arr("CHAPTARR"),
        book_paths=_env("BOOK_PATHS"),
        book_max_mb=_env.number("BOOK_MAX_MB", 50),
        llm=llm,
        radarr=radarr,
        sonarr=sonarr,
        poll_interval=_env.number("POLL_INTERVAL_SECONDS", 60),
        no_release_minutes=_env.number("NO_RELEASE_NOTICE_MINUTES", 30),
        track_days=_env.number("TRACK_DAYS", 30),
        history_idle_minutes=_env.number("CONVERSATION_IDLE_MINUTES", 30),
        minimum_availability=_env("RADARR_MINIMUM_AVAILABILITY", "released"),  # type: ignore[arg-type]
        quality_prompt_seconds=_env.number("QUALITY_PROMPT_SECONDS", 60),
        data_dir=_env("DATA_DIR", "/data"),  # type: ignore[arg-type]
        search_plan=plan,
        search_rare_days=max(1, _env.number("SEARCH_RARE_DAYS", 3)),
        bot_on=on(_env("TELEGRAM")),
        web_url=(_env("WEB_URL") or "").rstrip("/"),
        problems=_env.problems,
        gaps=_env.gaps,
    )
