from __future__ import annotations

import logging
from pathlib import Path

import aiosqlite


SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.connection: aiosqlite.Connection | None = None

    async def initialize(self) -> None:
        if self.connection is not None:
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = await aiosqlite.connect(self.path)
        self.connection.row_factory = aiosqlite.Row
        await self.connection.execute("PRAGMA foreign_keys = ON")
        await self.connection.execute("PRAGMA journal_mode = WAL")
        await self.connection.execute("PRAGMA busy_timeout = 5000")
        await self.connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        await self._migrate_existing_database()
        await self.connection.commit()
        logging.getLogger(__name__).info("Database initialized at %s", self.path)

    async def _migrate_existing_database(self) -> None:
        connection = self._require_connection()
        event_columns = await self._columns("events")
        event_additions = {
            "proposed_start_at_utc": "TEXT",
            "proposed_duration_minutes": "INTEGER",
            "notes": "TEXT",
            "imdb_id": "TEXT",
            "imdb_url": "TEXT",
            "tmdb_id": "INTEGER",
            "poster_path": "TEXT",
            "metadata_title": "TEXT",
            "rejection_reason": "TEXT",
            "discussion_thread_id": "INTEGER",
            "planned_end_notified_at_utc": "TEXT",
            "empty_since_utc": "TEXT",
            "voice_channel_created_at_utc": "TEXT",
            "thread_control_message_id": "INTEGER",
            "announcement_channel_id": "INTEGER",
        }
        for name, definition in event_additions.items():
            if name not in event_columns:
                await connection.execute(f"ALTER TABLE events ADD COLUMN {name} {definition}")

        await connection.executescript(
            """CREATE TABLE IF NOT EXISTS event_notifications (
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                notification_key TEXT NOT NULL,
                sent_at_utc TEXT NOT NULL,
                PRIMARY KEY (event_id, notification_key)
            );
            CREATE TABLE IF NOT EXISTS rsvps (
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL,
                response TEXT NOT NULL CHECK (response IN ('GOING', 'NOT_GOING')),
                updated_at_utc TEXT NOT NULL,
                PRIMARY KEY (event_id, user_id)
            );
            """
        )

        settings_columns = await self._columns("guild_settings")
        settings_additions = {
            "announcements_channel_id": "INTEGER",
            "schedule_message_id": "INTEGER",
            "voice_category_id": "INTEGER",
            "submission_ping_role_id": "INTEGER",
            "scheduled_ping_role_id": "INTEGER",
            "cleanup_grace_minutes": "INTEGER NOT NULL DEFAULT 1",
        }
        for name, definition in settings_additions.items():
            if name not in settings_columns:
                await connection.execute(
                    f"ALTER TABLE guild_settings ADD COLUMN {name} {definition}"
                )

        # Backfill the original announcement channel for existing events before
        # administrators merge or reconfigure their public Movie Night channel.
        await connection.execute(
            """UPDATE events
               SET announcement_channel_id = (
                   SELECT announcements_channel_id FROM guild_settings
                   WHERE guild_settings.guild_id = events.guild_id
               )
               WHERE announcement_channel_id IS NULL AND announcement_message_id IS NOT NULL"""
        )

        # Phase 4 standardizes the empty-channel grace period to one minute.
        await connection.execute("UPDATE guild_settings SET cleanup_grace_minutes = 1")

    async def _columns(self, table: str) -> set[str]:
        connection = self._require_connection()
        async with connection.execute(f"PRAGMA table_info({table})") as cursor:
            rows = await cursor.fetchall()
        return {row["name"] for row in rows}

    async def fetch_all(self, query: str, parameters: tuple = ()) -> list[aiosqlite.Row]:
        connection = self._require_connection()
        async with connection.execute(query, parameters) as cursor:
            return await cursor.fetchall()

    async def fetch_one(self, query: str, parameters: tuple = ()) -> aiosqlite.Row | None:
        connection = self._require_connection()
        async with connection.execute(query, parameters) as cursor:
            return await cursor.fetchone()

    async def execute(self, query: str, parameters: tuple = ()) -> int:
        connection = self._require_connection()
        async with connection.execute(query, parameters) as cursor:
            await connection.commit()
            return cursor.rowcount

    async def insert(self, query: str, parameters: tuple = ()) -> int:
        connection = self._require_connection()
        async with connection.execute(query, parameters) as cursor:
            row_id = cursor.lastrowid
            await connection.commit()
            return int(row_id)

    def _require_connection(self) -> aiosqlite.Connection:
        if self.connection is None:
            raise RuntimeError("Database has not been initialized")
        return self.connection

    async def close(self) -> None:
        if self.connection is not None:
            await self.connection.close()
            self.connection = None
