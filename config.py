from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    discord_token: str
    guild_id: int | None
    database_path: Path
    timezone: str
    log_level: str
    tmdb_api_token: str


def _optional_int(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer Discord ID") from exc
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def load_settings() -> Settings:
    load_dotenv()

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token or token == "replace_me":
        raise RuntimeError("Set DISCORD_TOKEN in your .env file before starting the bot.")

    timezone_name = os.getenv("TIMEZONE", "America/New_York").strip()
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"TIMEZONE is not a valid IANA timezone: {timezone_name}") from exc

    database_path = Path(os.getenv("DATABASE_PATH", "./data/movie_night.db")).expanduser()
    database_path.parent.mkdir(parents=True, exist_ok=True)

    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR, or CRITICAL")

    return Settings(
        discord_token=token,
        guild_id=_optional_int("GUILD_ID"),
        database_path=database_path,
        timezone=timezone_name,
        log_level=log_level,
        tmdb_api_token=os.getenv("TMDB_API_TOKEN", "").strip(),
    )
