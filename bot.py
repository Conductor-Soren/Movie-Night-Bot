from __future__ import annotations

import logging

import discord
from discord.ext import commands

from config import Settings, load_settings
from database.database import Database


class MovieNightBot(commands.Bot):
    def __init__(self, settings: Settings, database: Database) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.settings = settings
        self.database = database

    async def setup_hook(self) -> None:
        await self.database.initialize()
        await self.load_extension("cogs.event_runtime")
        await self.load_extension("cogs.event_commands")

        if self.settings.guild_id:
            guild = discord.Object(id=self.settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logging.info(
                "Synced %d application command(s) to guild %s",
                len(synced),
                self.settings.guild_id,
            )
        else:
            synced = await self.tree.sync()
            logging.info("Synced %d global application command(s)", len(synced))

    async def close(self) -> None:
        await self.database.close()
        await super().close()


async def main() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    logging.getLogger("discord").setLevel(logging.INFO)

    database = Database(settings.database_path)
    bot = MovieNightBot(settings, database)
    async with bot:
        await bot.start(settings.discord_token)


if __name__ == "__main__":
    import asyncio

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
