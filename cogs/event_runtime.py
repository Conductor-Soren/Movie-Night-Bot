from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

log = logging.getLogger(__name__)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now_utc().isoformat()


class RSVPView(discord.ui.View):
    def __init__(self, bot: commands.Bot, event_id: int) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.event_id = event_id
        going = discord.ui.Button(
            label="Going",
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id=f"movie:rsvp:going:{event_id}",
        )
        going.callback = self.going_callback
        self.add_item(going)

    async def going_callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Use this RSVP button in the server.", ephemeral=True
            )
            return

        event = await self.bot.database.fetch_one(
            """SELECT status, announcement_channel_id, announcement_message_id,
                      discussion_thread_id
               FROM events WHERE id = ? AND guild_id = ?""",
            (self.event_id, interaction.guild_id),
        )
        if event is None or event["status"] != "SCHEDULED":
            await interaction.response.send_message(
                "RSVPs are closed for this event.", ephemeral=True
            )
            return

        await self.bot.database.execute(
            """INSERT INTO rsvps (event_id, user_id, response, updated_at_utc)
               VALUES (?, ?, 'GOING', ?)
               ON CONFLICT(event_id, user_id) DO UPDATE SET
               response = 'GOING', updated_at_utc = excluded.updated_at_utc""",
            (self.event_id, interaction.user.id, iso_now()),
        )
        counts = await self.bot.database.fetch_one(
            "SELECT COUNT(*) AS going FROM rsvps WHERE event_id = ? AND response = 'GOING'",
            (self.event_id,),
        )
        going_count = int(counts["going"] or 0) if counts else 0

        # Try to add the member to the event's public discussion thread.
        # The RSVP itself remains saved even if Discord denies this operation.
        thread_joined = False
        thread_error = None
        if event["discussion_thread_id"]:
            try:
                thread = interaction.guild.get_thread(int(event["discussion_thread_id"]))
                if thread is None:
                    fetched = await self.bot.fetch_channel(int(event["discussion_thread_id"]))
                    thread = fetched if isinstance(fetched, discord.Thread) else None
                if isinstance(thread, discord.Thread):
                    if thread.archived:
                        await thread.edit(archived=False)
                    await thread.add_user(interaction.user)
                    thread_joined = True
                else:
                    thread_error = "I couldn't find the discussion thread."
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                log.warning("Could not add RSVP user %s to event %s thread: %s", interaction.user.id, self.event_id, exc)
                thread_error = "Discord wouldn't let me add you to the discussion thread."

        # Update the original announcement in place so its Going count stays current.
        announcement_updated = False
        try:
            channel_id = event["announcement_channel_id"]
            message_id = event["announcement_message_id"]
            if channel_id and message_id:
                channel = interaction.guild.get_channel(int(channel_id))
                if channel is None:
                    channel = await self.bot.fetch_channel(int(channel_id))
                if isinstance(channel, discord.TextChannel):
                    message = await channel.fetch_message(int(message_id))
                    if message.embeds:
                        embed = discord.Embed.from_dict(message.embeds[0].to_dict())
                        field_index = next(
                            (i for i, field in enumerate(embed.fields)
                             if field.name.casefold() == "going"),
                            None,
                        )
                        value = f"{going_count} {'person' if going_count == 1 else 'people'}"
                        if field_index is None:
                            embed.add_field(name="Going", value=value, inline=True)
                        else:
                            embed.set_field_at(field_index, name="Going", value=value, inline=True)
                        await message.edit(embed=embed)
                        announcement_updated = True
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            log.warning("Could not update Going count for event %s: %s", self.event_id, exc)

        message = f"Your RSVP is recorded: **Going**. **{going_count}** {'person is' if going_count == 1 else 'people are'} going."
        if thread_joined:
            message += " You've been added to the discussion thread."
        elif thread_error:
            message += f" {thread_error}"
        if not announcement_updated:
            message += " The announcement count couldn't be refreshed, but your RSVP is saved."
        await interaction.response.send_message(message, ephemeral=True)



class EventRuntime(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._ready_once = False

    async def cog_load(self) -> None:
        rows = await self.bot.database.fetch_all(
            "SELECT id FROM events WHERE status = 'SCHEDULED' AND announcement_message_id IS NOT NULL"
        )
        for row in rows:
            event_id = int(row["id"])
            view = RSVPView(self.bot, event_id)
            self.bot.add_view(view)
            event = await self.bot.database.fetch_one(
                "SELECT guild_id, announcement_message_id, announcement_channel_id FROM events WHERE id = ?",
                (event_id,),
            )
            if event and event["announcement_message_id"]:
                channel_id = event["announcement_channel_id"]
                if channel_id:
                    try:
                        channel = self.bot.get_channel(int(channel_id))
                        if channel is None:
                            channel = await self.bot.fetch_channel(int(channel_id))
                        if isinstance(channel, discord.TextChannel):
                            message = await channel.fetch_message(int(event["announcement_message_id"]))
                            await message.edit(view=view)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        log.exception(
                            "Could not refresh RSVP controls for event %s", event_id
                        )

    def cog_unload(self) -> None:
        self.event_worker.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.event_worker.is_running():
            self.event_worker.start()
        if not self._ready_once:
            self._ready_once = True
            await self.recover_empty_channels()
        log.info("Event runtime is ready")

    @tasks.loop(seconds=30)
    async def event_worker(self) -> None:
        try:
            await self.process_scheduled_events()
            await self.process_active_events()
            await self.process_empty_channels()
        except Exception:
            log.exception("Event worker iteration failed")

    @event_worker.before_loop
    async def before_event_worker(self) -> None:
        await self.bot.wait_until_ready()

    async def process_scheduled_events(self) -> None:
        rows = await self.bot.database.fetch_all(
            """SELECT * FROM events WHERE status = 'SCHEDULED' AND start_at_utc IS NOT NULL"""
        )
        now = now_utc()
        for event in rows:
            try:
                await self.reconcile_voice_channel(event)
                refreshed = await self.bot.database.fetch_one(
                    "SELECT * FROM events WHERE id = ?", (event["id"],)
                )
                if refreshed is None or refreshed["status"] != "SCHEDULED":
                    continue
                event = refreshed
                start = datetime.fromisoformat(event["start_at_utc"])
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
                minutes_until = (start - now).total_seconds() / 60

                for minute_mark in (30, 10):
                    key = f"reminder_{minute_mark}"
                    in_window = (
                        25 < minutes_until <= 30
                        if minute_mark == 30
                        else 0 < minutes_until <= 10
                    )
                    if in_window:
                        await self.send_once(event, key, self.reminder_text(event, minute_mark))

                if minutes_until <= 10 and minutes_until > -event["duration_minutes"]:
                    if not event["voice_channel_id"]:
                        await self.create_event_voice_channel(event)
            except Exception:
                log.exception("Scheduled-event processing failed for event %s", event["id"])

    async def reconcile_voice_channel(self, event) -> None:
        """Clear stale database references when a temporary Stage Channel was deleted."""
        channel_id = event["voice_channel_id"]
        if not channel_id:
            if event["voice_channel_created_at_utc"]:
                await self.bot.database.execute(
                    "UPDATE events SET voice_channel_created_at_utc = NULL, empty_since_utc = NULL, "
                    "updated_at_utc = ? WHERE id = ? AND voice_channel_id IS NULL",
                    (iso_now(), event["id"]),
                )
            return

        guild = self.bot.get_guild(int(event["guild_id"]))
        if guild is None:
            return

        channel = guild.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(channel_id))
            except discord.NotFound:
                channel = None
            except (discord.Forbidden, discord.HTTPException):
                log.exception(
                    "Could not verify Stage Channel %s for event %s",
                    channel_id, event["id"],
                )
                return

        if isinstance(channel, discord.StageChannel):
            return

        await self.bot.database.execute(
            "UPDATE events SET voice_channel_id = NULL, voice_channel_created_at_utc = NULL, "
            "empty_since_utc = NULL, updated_at_utc = ? WHERE id = ? AND voice_channel_id = ?",
            (iso_now(), event["id"], channel_id),
        )
        log.warning(
            "Cleared missing stage-channel reference %s for event %s",
            channel_id, event["id"],
        )

    def reminder_text(self, event, minutes: int) -> str:
        host = f"<@{event['assigned_host_id']}>" if event["assigned_host_id"] else "the event host"
        return f"🎬 **{event['movie_title']}** starts in **{minutes} minutes**! Host: {host}."

    async def send_once(
        self, event, key: str, content: str,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> None:
        existing = await self.bot.database.fetch_one(
            "SELECT 1 FROM event_notifications WHERE event_id = ? AND notification_key = ?",
            (event["id"], key),
        )
        if existing:
            return
        guild = self.bot.get_guild(int(event["guild_id"]))
        if guild is None:
            return
        target = None
        if event["discussion_thread_id"]:
            target = guild.get_thread(int(event["discussion_thread_id"]))
            if target is None:
                try:
                    target = await self.bot.fetch_channel(int(event["discussion_thread_id"]))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    target = None
        if target is None:
            settings = await self.bot.database.fetch_one(
                "SELECT announcements_channel_id FROM guild_settings WHERE guild_id = ?",
                (guild.id,),
            )
            if settings and settings["announcements_channel_id"]:
                target = guild.get_channel(int(settings["announcements_channel_id"]))
        if target is None:
            return
        await target.send(content, allowed_mentions=allowed_mentions)
        await self.bot.database.execute(
            "INSERT OR IGNORE INTO event_notifications (event_id, notification_key, sent_at_utc) VALUES (?, ?, ?)",
            (event["id"], key, iso_now()),
        )

    async def create_event_voice_channel(self, event) -> None:
        guild = self.bot.get_guild(int(event["guild_id"]))
        if guild is None:
            return
        # Recheck immediately before creating to avoid duplicate channels after overlapping worker runs.
        fresh = await self.bot.database.fetch_one(
            "SELECT voice_channel_id, voice_channel_created_at_utc, status FROM events WHERE id = ?", (event["id"],)
        )
        if (fresh is None or fresh["status"] not in {"SCHEDULED", "ACTIVE"}
                or fresh["voice_channel_id"] or fresh["voice_channel_created_at_utc"]):
            return
        settings = await self.bot.database.fetch_one(
            "SELECT voice_category_id FROM guild_settings WHERE guild_id = ?", (guild.id,)
        )
        category = guild.get_channel(int(settings["voice_category_id"])) if settings and settings["voice_category_id"] else None
        safe_name = "".join(ch for ch in event["movie_title"].lower().replace(" ", "-") if ch.isalnum() or ch == "-")[:70]
        host = guild.get_member(int(event["assigned_host_id"])) if event["assigned_host_id"] else None
        if host is None and event["assigned_host_id"]:
            try:
                host = await guild.fetch_member(int(event["assigned_host_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                host = None
        if host is None:
            log.error("Cannot create Stage Channel for event %s: assigned host is unavailable", event["id"])
            return

        # Start with the category's complete permission-overwrite set so
        # verification roles and any other category access rules are retained.
        # These are copied onto this channel; the category and server roles are
        # never modified.
        overwrites = dict(category.overwrites) if isinstance(category, discord.CategoryChannel) else {}

        # Keep the category's view/connect decisions intact. Only apply the
        # Stage audience controls here: everyone joins as listeners and may
        # request to speak, subject to the category's existing access rules.
        everyone_overwrite = overwrites.get(guild.default_role, discord.PermissionOverwrite())
        everyone_overwrite.speak = False
        everyone_overwrite.request_to_speak = True
        overwrites[guild.default_role] = everyone_overwrite

        # Grant Stage moderator capabilities to the assigned host only.
        # Deliberately do not override view_channel/connect: those remain
        # governed by the copied category permissions and verification roles.
        host_overwrite = overwrites.get(host, discord.PermissionOverwrite())
        host_overwrite.speak = True
        host_overwrite.manage_channels = True
        host_overwrite.mute_members = True
        host_overwrite.move_members = True
        overwrites[host] = host_overwrite
        channel = await guild.create_stage_channel(
            name=f"movie-{safe_name or event['id']}",
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
            reason=f"Temporary Stage Channel for Movie Night #{event['id']}",
        )
        changed = await self.bot.database.execute(
            "UPDATE events SET voice_channel_id = ?, voice_channel_created_at_utc = ?, updated_at_utc = ? WHERE id = ? AND voice_channel_id IS NULL AND voice_channel_created_at_utc IS NULL AND status IN ('SCHEDULED', 'ACTIVE')",
            (channel.id, iso_now(), iso_now(), event["id"]),
        )
        if not changed:
            await channel.delete(reason="Duplicate event Stage Channel cleanup")
            return
        # The Stage Channel is created ahead of time but remains unopened until
        # the assigned host starts the event.

    async def process_active_events(self) -> None:
        rows = await self.bot.database.fetch_all(
            "SELECT * FROM events WHERE status = 'ACTIVE' AND scheduled_end_at_utc IS NOT NULL"
        )
        now = now_utc()
        for event in rows:
            try:
                await self.reconcile_voice_channel(event)
                refreshed = await self.bot.database.fetch_one(
                    "SELECT * FROM events WHERE id = ?", (event["id"],)
                )
                if refreshed is None or refreshed["status"] != "ACTIVE":
                    continue
                event = refreshed

                if not event["voice_channel_id"]:
                    await self.create_event_voice_channel(event)
                    event = await self.bot.database.fetch_one(
                        "SELECT * FROM events WHERE id = ?", (event["id"],)
                    ) or event

                end = datetime.fromisoformat(event["scheduled_end_at_utc"])
                if end.tzinfo is None:
                    end = end.replace(tzinfo=timezone.utc)
                if end <= now and not event["planned_end_notified_at_utc"]:
                    guild = self.bot.get_guild(int(event["guild_id"]))
                    if guild:
                        host = guild.get_member(int(event["assigned_host_id"])) if event["assigned_host_id"] else None
                        content = f"⏰ The planned duration for **{event['movie_title']}** has elapsed."
                        if host:
                            content += f" {host.mention}, you can end the event with `/movie end {event['id']}` when ready."
                        sent = await self.send_event_message(event, content)
                        if sent:
                            await self.bot.database.execute(
                                "UPDATE events SET planned_end_notified_at_utc = ?, updated_at_utc = ? "
                                "WHERE id = ? AND planned_end_notified_at_utc IS NULL",
                                (iso_now(), iso_now(), event["id"]),
                            )
            except Exception:
                log.exception("Active-event processing failed for event %s", event["id"])

    async def send_event_message(self, event, content: str) -> bool:
        guild = self.bot.get_guild(int(event["guild_id"]))
        if not guild:
            return False
        target = None
        if event["discussion_thread_id"]:
            target = guild.get_thread(int(event["discussion_thread_id"]))
            if target is None:
                try:
                    target = await self.bot.fetch_channel(int(event["discussion_thread_id"]))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    target = None
        if target is None:
            settings = await self.bot.database.fetch_one(
                "SELECT announcements_channel_id FROM guild_settings WHERE guild_id = ?",
                (guild.id,),
            )
            if settings and settings["announcements_channel_id"]:
                target = guild.get_channel(int(settings["announcements_channel_id"]))
        if target:
            await target.send(content)
            return True
        return False

    async def recover_empty_channels(self) -> None:
        rows = await self.bot.database.fetch_all(
            "SELECT * FROM events WHERE status IN ('ACTIVE', 'COMPLETED', 'CANCELLED') AND voice_channel_id IS NOT NULL"
        )
        for event in rows:
            guild = self.bot.get_guild(int(event["guild_id"]))
            channel = guild.get_channel(int(event["voice_channel_id"])) if guild else None
            if isinstance(channel, discord.StageChannel) and len(channel.members) == 0 and not event["empty_since_utc"]:
                await self.bot.database.execute(
                    "UPDATE events SET empty_since_utc = ?, updated_at_utc = ? WHERE id = ?",
                    (iso_now(), iso_now(), event["id"]),
                )

    async def process_empty_channels(self) -> None:
        rows = await self.bot.database.fetch_all(
            "SELECT * FROM events WHERE status IN ('ACTIVE', 'COMPLETED', 'CANCELLED') "
            "AND voice_channel_id IS NOT NULL AND empty_since_utc IS NOT NULL"
        )
        now = now_utc()
        for event in rows:
            try:
                empty_since = datetime.fromisoformat(event["empty_since_utc"])
                if empty_since.tzinfo is None:
                    empty_since = empty_since.replace(tzinfo=timezone.utc)

                settings = await self.bot.database.fetch_one(
                    "SELECT cleanup_grace_minutes FROM guild_settings WHERE guild_id = ?",
                    (event["guild_id"],),
                )
                grace = max(1, int(settings["cleanup_grace_minutes"])) if settings else 1
                if now - empty_since < timedelta(minutes=grace):
                    continue

                guild = self.bot.get_guild(int(event["guild_id"]))
                if guild is None:
                    continue

                channel = guild.get_channel(int(event["voice_channel_id"]))
                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(int(event["voice_channel_id"]))
                    except discord.NotFound:
                        channel = None
                    except (discord.Forbidden, discord.HTTPException):
                        log.exception(
                            "Could not inspect empty Stage Channel for event %s", event["id"]
                        )
                        continue

                if isinstance(channel, discord.StageChannel) and channel.members:
                    await self.bot.database.execute(
                        "UPDATE events SET empty_since_utc = NULL, updated_at_utc = ? WHERE id = ?",
                        (iso_now(), event["id"]),
                    )
                    continue

                if isinstance(channel, discord.StageChannel):
                    try:
                        await channel.delete(
                            reason=f"Empty Movie Night channel cleanup for event #{event['id']}"
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        log.exception("Could not delete empty Stage Channel %s", channel.id)
                        continue

                await self.bot.database.execute(
                    "UPDATE events SET voice_channel_id = NULL, voice_channel_created_at_utc = NULL, "
                    "empty_since_utc = NULL, updated_at_utc = ? WHERE id = ?",
                    (iso_now(), event["id"]),
                )
                log.info("Cleaned up temporary Stage Channel for event %s", event["id"])
            except Exception:
                log.exception("Empty-channel cleanup failed for event %s", event["id"])

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        channel_ids = {ch.id for ch in (before.channel, after.channel) if ch is not None}
        if not channel_ids:
            return
        placeholders = ",".join("?" for _ in channel_ids)
        rows = await self.bot.database.fetch_all(
            f"SELECT id, status, voice_channel_id FROM events WHERE guild_id = ? AND voice_channel_id IN ({placeholders})",
            (member.guild.id, *channel_ids),
        )
        for event in rows:
            channel = member.guild.get_channel(int(event["voice_channel_id"]))
            if not isinstance(channel, discord.StageChannel):
                continue
            if event["status"] not in {"ACTIVE", "COMPLETED", "CANCELLED"}:
                continue
            if channel.members:
                await self.bot.database.execute(
                    "UPDATE events SET empty_since_utc = NULL, updated_at_utc = ? WHERE id = ?",
                    (iso_now(), event["id"]),
                )
            else:
                await self.bot.database.execute(
                    "UPDATE events SET empty_since_utc = ?, updated_at_utc = ? WHERE id = ?",
                    (iso_now(), iso_now(), event["id"]),
                )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventRuntime(bot))
