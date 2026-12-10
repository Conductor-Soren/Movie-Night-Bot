from __future__ import annotations

import calendar
import logging
import re
from datetime import date, datetime, time, timezone

import aiohttp
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands

from cogs.event_runtime import RSVPView


log = logging.getLogger(__name__)


IMDB_URL_PATTERN = re.compile(r"^https?://(?:www\.)?imdb\.com/title/(tt\d+)(?:/.*)?$", re.IGNORECASE)
POSTER_PATH_PATTERN = re.compile(r"^/[A-Za-z0-9._-]+$")


def extract_imdb_id(value: str) -> str | None:
    match = IMDB_URL_PATTERN.fullmatch(value.strip())
    return match.group(1) if match else None


def poster_url(poster_path: str | None) -> str | None:
    if not poster_path or not POSTER_PATH_PATTERN.fullmatch(poster_path):
        return None
    return f"https://image.tmdb.org/t/p/w500{poster_path}"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_local_start(date_value: str, time_value: str, timezone_name: str) -> datetime:
    try:
        local_date = datetime.strptime(date_value.strip(), "%Y-%m-%d").date()
        local_time = time.fromisoformat(time_value.strip())
        zone = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Use a date like 2026-12-31 and a 24-hour time like 19:30.") from exc

    if local_time.second or local_time.microsecond:
        raise ValueError("Enter the time as HH:MM, without seconds.")
    local_start = datetime.combine(local_date, local_time, tzinfo=zone)
    if local_start <= datetime.now(timezone.utc).astimezone(zone):
        raise ValueError("That date and time has already passed. Choose a future time.")
    return local_start.astimezone(timezone.utc)


class EventCommands(commands.Cog):
    movie = app_commands.Group(name="movie", description="Movie Night event commands")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._refreshed_guilds: set[int] = set()
        self._controls_recovered = False

    async def _lookup_imdb_movie(self, imdb_id: str) -> dict | None:
        token = getattr(self.bot.settings, "tmdb_api_token", "")
        if not token:
            log.info("TMDB lookup skipped because TMDB_API_TOKEN is not configured")
            return None
        url = f"https://api.themoviedb.org/3/find/{imdb_id}"
        headers = {"Authorization": f"Bearer {token}", "accept": "application/json"}
        try:
            timeout = aiohttp.ClientTimeout(total=8)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    url, params={"external_source": "imdb_id"}, headers=headers
                ) as response:
                    if response.status != 200:
                        log.warning("TMDB lookup returned HTTP %s for IMDb ID %s", response.status, imdb_id)
                        return None
                    payload = await response.json(content_type=None)
            if not isinstance(payload, dict):
                return None
            matches = payload.get("movie_results") or []
            if not matches:
                log.info("TMDB did not find a movie for IMDb ID %s", imdb_id)
                return None
            match = matches[0]
            if match.get("adult") is True:
                log.info("TMDB adult-flagged title omitted from poster lookup for IMDb ID %s", imdb_id)
                return None
            return {
                "tmdb_id": match.get("id"),
                "poster_path": match.get("poster_path"),
                "metadata_title": match.get("title"),
            }
        except (aiohttp.ClientError, TimeoutError, ValueError):
            log.exception("TMDB lookup failed for IMDb ID %s", imdb_id)
            return None

    async def cog_load(self) -> None:
        pending = await self.bot.database.fetch_all(
            "SELECT id FROM events WHERE status = 'PENDING_APPROVAL' AND proposal_message_id IS NOT NULL"
        )
        for row in pending:
            self.bot.add_view(ProposalReviewView(self, int(row["id"])))
        controlled = await self.bot.database.fetch_all(
            "SELECT id, status, thread_control_message_id FROM events "
            "WHERE status IN ('SCHEDULED', 'ACTIVE') AND thread_control_message_id IS NOT NULL"
        )
        for row in controlled:
            self.bot.add_view(
                EventControlView(self, int(row["id"]), status=row["status"]),
                message_id=int(row["thread_control_message_id"]),
            )

    async def _settings(self, guild_id: int):
        return await self.bot.database.fetch_one(
            "SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,)
        )

    async def _update_announcement_status(
        self, guild: discord.Guild, event, status: str, reason: str | None = None
    ) -> None:
        """Edit the exact original announcement message, wherever it was posted."""
        message_id = event["announcement_message_id"]
        if not message_id:
            log.error("Event %s has no announcement_message_id", event["id"])
            return

        channel_id = event["announcement_channel_id"] if "announcement_channel_id" in event.keys() else None
        if not channel_id:
            settings = await self._settings(guild.id)
            channel_id = settings["announcements_channel_id"] if settings else None
        if not channel_id:
            log.error("No announcement channel ID stored for event %s", event["id"])
            return

        channel = guild.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(channel_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.exception("Could not fetch announcement channel %s for event %s", channel_id, event["id"])
                return
        if not isinstance(channel, discord.TextChannel):
            log.error("Announcement channel %s is not a text channel", channel_id)
            return

        try:
            message = await channel.fetch_message(int(message_id))
            if not message.embeds:
                log.error("Original announcement %s has no embed", message_id)
                return
            embed = discord.Embed.from_dict(message.embeds[0].to_dict())
            old_fields = list(embed.fields)
            embed.clear_fields()
            for field in old_fields:
                if field.name.casefold() not in {"status", "reason"}:
                    embed.add_field(name=field.name, value=field.value, inline=field.inline)

            if status == "ACTIVE":
                embed.color = discord.Color.gold()
                embed.add_field(name="Status", value="🟡 LIVE NOW", inline=False)
                content = "🎬 This Movie Night is now live!"
            elif status == "COMPLETED":
                embed.color = discord.Color.dark_grey()
                embed.add_field(name="Status", value="🏁 COMPLETED", inline=False)
                content = "🏁 This Movie Night has ended. Thanks for watching!"
            elif status == "CANCELLED":
                embed.color = discord.Color.red()
                embed.add_field(name="Status", value="❌ CANCELLED", inline=False)
                if reason and reason.strip():
                    embed.add_field(name="Reason", value=reason.strip()[:1024], inline=False)
                content = "This Movie Night has been cancelled."
            else:
                return

            await message.edit(content=content, embed=embed, view=None)
            log.info(
                "Updated original announcement %s in channel %s for event %s to %s",
                message_id, channel_id, event["id"], status,
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.exception("Could not edit original announcement %s for event %s", message_id, event["id"])

    async def _notify_rsvps_when_started(self, guild: discord.Guild, event) -> None:
        """Ping Going RSVPs in the discussion thread once the Stage Channel is open."""
        existing = await self.bot.database.fetch_one(
            "SELECT 1 FROM event_notifications WHERE event_id = ? AND notification_key = 'rsvp_start_ping'",
            (event["id"],),
        )
        if existing:
            return

        fresh = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ?",
            (event["id"], guild.id),
        )
        if fresh is None or not fresh["voice_channel_id"]:
            log.warning("Cannot send RSVP start ping for event %s: Stage Channel is not open", event["id"])
            return

        voice_channel = guild.get_channel(int(fresh["voice_channel_id"]))
        if not isinstance(voice_channel, discord.StageChannel):
            try:
                voice_channel = await self.bot.fetch_channel(int(fresh["voice_channel_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                voice_channel = None
        if not isinstance(voice_channel, discord.StageChannel):
            log.warning("Cannot send RSVP start ping for event %s: Stage Channel unavailable", event["id"])
            return

        going = await self.bot.database.fetch_all(
            "SELECT user_id FROM rsvps WHERE event_id = ? AND response = 'GOING' ORDER BY updated_at_utc",
            (event["id"],),
        )
        user_ids = [int(row["user_id"]) for row in going]
        mentions = " ".join(f"<@{user_id}>" for user_id in user_ids)
        content = f"🎬 **{fresh['movie_title']} is starting now!** The Stage Channel is open: {voice_channel.mention}"
        if mentions:
            content += f"\n{mentions}"

        thread = guild.get_thread(int(fresh["discussion_thread_id"])) if fresh["discussion_thread_id"] else None
        if thread is None and fresh["discussion_thread_id"]:
            try:
                thread = await self.bot.fetch_channel(int(fresh["discussion_thread_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                thread = None
        if thread is None:
            log.error("Cannot send RSVP start ping for event %s: discussion thread unavailable", event["id"])
            return

        allowed_mentions = discord.AllowedMentions(
            users=[discord.Object(id=user_id) for user_id in user_ids],
            roles=False,
            everyone=False,
        )
        await thread.send(content, allowed_mentions=allowed_mentions)
        await self.bot.database.execute(
            "INSERT OR IGNORE INTO event_notifications (event_id, notification_key, sent_at_utc) VALUES (?, 'rsvp_start_ping', ?)",
            (event["id"], utc_now_iso()),
        )

    async def _is_organizer(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            return False
        settings = await self._settings(interaction.guild.id)
        if settings is None or not settings["organizer_role_id"]:
            return interaction.user.guild_permissions.manage_guild
        role_id = int(settings["organizer_role_id"])
        return (
            interaction.user.guild_permissions.manage_guild
            or any(role.id == role_id for role in getattr(interaction.user, "roles", []))
        )

    async def _write_audit(
        self, event_id: int | None, actor_id: int | None, action: str, details: str | None = None
    ) -> None:
        await self.bot.database.execute(
            "INSERT INTO audit_log (event_id, actor_id, action, details, created_at_utc) VALUES (?, ?, ?, ?, ?)",
            (event_id, actor_id, action, details, utc_now_iso()),
        )

    @movie.command(name="configure", description="Configure the Movie Night channels and organizer role")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(
        submission_ping_role="Role to notify in the review channel whenever a member submits a movie",
        scheduled_ping_role="Opt-in role to notify when a movie is officially scheduled",
    )
    async def configure(
        self,
        interaction: discord.Interaction,
        organizer_role: discord.Role,
        movie_channel: discord.TextChannel,
        review_channel: discord.TextChannel,
        schedule_channel: discord.TextChannel,
        timezone_name: str = "America/New_York",
        voice_category: discord.CategoryChannel | None = None,
        submission_ping_role: discord.Role | None = None,
        scheduled_ping_role: discord.Role | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return
        try:
            ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            await interaction.response.send_message(
                "That timezone is not valid. Use an IANA name such as `America/New_York`.",
                ephemeral=True,
            )
            return

        await self.bot.database.execute(
            """INSERT INTO guild_settings (
                   guild_id, organizer_role_id, suggestions_channel_id, review_channel_id,
                   announcements_channel_id, schedule_channel_id, timezone, voice_category_id,
                   submission_ping_role_id, scheduled_ping_role_id
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(guild_id) DO UPDATE SET
                   organizer_role_id = excluded.organizer_role_id,
                   suggestions_channel_id = excluded.suggestions_channel_id,
                   review_channel_id = excluded.review_channel_id,
                   announcements_channel_id = excluded.announcements_channel_id,
                   schedule_channel_id = excluded.schedule_channel_id,
                   timezone = excluded.timezone,
                   voice_category_id = COALESCE(excluded.voice_category_id, guild_settings.voice_category_id),
                   submission_ping_role_id = COALESCE(excluded.submission_ping_role_id, guild_settings.submission_ping_role_id),
                   scheduled_ping_role_id = COALESCE(excluded.scheduled_ping_role_id, guild_settings.scheduled_ping_role_id)""",
            (
                interaction.guild.id,
                organizer_role.id,
                movie_channel.id,
                review_channel.id,
                movie_channel.id,
                schedule_channel.id,
                timezone_name,
                voice_category.id if voice_category else None,
                submission_ping_role.id if submission_ping_role else None,
                scheduled_ping_role.id if scheduled_ping_role else None,
            ),
        )
        await interaction.response.send_message(
            "Movie Night is configured. Members can use `/movie submit` in "
            f"{movie_channel.mention}, and official movie announcements will appear in that same channel. "
            f"The live schedule will appear in {schedule_channel.mention}."
            + (f" Temporary movie Stage Channels will be created under {voice_category.name}." if voice_category else " Existing voice category setting was left unchanged.")
            + (f" The {submission_ping_role.mention} role will be pinged for new submissions." if submission_ping_role else "")
            + (f" The {scheduled_ping_role.mention} role will be pinged when movies are scheduled." if scheduled_ping_role else ""),
            ephemeral=True,
        )
        await self.refresh_schedule(interaction.guild.id)

    @movie.command(name="submit", description="Submit a movie for organizer approval")
    async def submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return
        settings = await self._settings(interaction.guild.id)
        if settings is None or not settings["review_channel_id"]:
            await interaction.response.send_message(
                "Movie Night has not been configured yet. Ask a server administrator to run `/movie configure`.",
                ephemeral=True,
            )
            return
        if settings["suggestions_channel_id"] and interaction.channel_id != int(settings["suggestions_channel_id"]):
            channel = interaction.guild.get_channel(int(settings["suggestions_channel_id"]))
            where = channel.mention if channel else "the configured suggestions channel"
            await interaction.response.send_message(f"Please submit movies in {where}.", ephemeral=True)
            return
        timezone_name = settings["timezone"] if settings else "America/New_York"
        await interaction.response.send_message(
            "Choose your preferred date for the Movie Night:",
            view=CalendarDatePickerView(self, timezone_name, action="proposal"),
            ephemeral=True,
        )

    @movie.command(name="info", description="View detailed information about a Movie Night")
    async def movie_info(self, interaction: discord.Interaction, event_id: int) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return
        if not await self._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can view event details.", ephemeral=True)
            return

        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ?",
            (event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.response.send_message("I couldn't find that Movie Night.", ephemeral=True)
            return

        rsvps = await self.bot.database.fetch_all(
            "SELECT user_id, response FROM rsvps WHERE event_id = ? ORDER BY updated_at_utc",
            (event_id,),
        )
        going = [int(row["user_id"]) for row in rsvps if row["response"] == "GOING"]
        not_going = sum(1 for row in rsvps if row["response"] == "NOT_GOING")
        settings = await self._settings(interaction.guild.id)
        timezone_name = event["timezone"] or (settings["timezone"] if settings else "America/New_York")
        start_value = event["start_at_utc"] or event["proposed_start_at_utc"]
        if start_value:
            start = datetime.fromisoformat(start_value)
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            when = discord.utils.format_dt(start.astimezone(ZoneInfo(timezone_name)), style="F")
        else:
            when = "Not scheduled"
        host = f"<@{event['assigned_host_id']}>" if event["assigned_host_id"] else "Not assigned"
        embed = discord.Embed(
            title=f"🎬 {event['movie_title']} · #{event_id}",
            color=discord.Color.blurple(),
        )
        if event["poster_path"]:
            embed.set_thumbnail(url=poster_url(event["poster_path"]))
        if event["imdb_url"]:
            embed.add_field(name="IMDb", value=f"[View movie details]({event['imdb_url']})", inline=False)
        embed.add_field(name="Status", value=event["status"].replace("_", " ").title(), inline=True)
        embed.add_field(name="Host", value=host, inline=True)
        embed.add_field(name="When", value=when, inline=False)
        embed.add_field(name="Duration", value=f"{event['duration_minutes']} minutes", inline=True)
        embed.add_field(name="RSVPs", value=f"Going: {len(going)} · Can't go: {not_going}", inline=True)
        if event["notes"]:
            embed.add_field(name="Notes", value=event["notes"][:1024], inline=False)
        if going:
            mentions = ", ".join(f"<@{user_id}>" for user_id in going[:30])
            if len(going) > 30:
                mentions += f" and {len(going) - 30} more"
            embed.add_field(name="Going members", value=mentions[:1024], inline=False)
        if event["discussion_thread_id"]:
            embed.add_field(
                name="Discussion",
                value=f"https://discord.com/channels/{interaction.guild.id}/{event['discussion_thread_id']}",
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @movie.command(name="edit", description="Edit a scheduled Movie Night's title, notes, or host")
    @app_commands.describe(
        event_id="The Movie Night event ID",
        title="New movie title (leave blank to keep the current title)",
        notes="New notes (leave blank to keep the current notes)",
        host="New assigned host (leave blank to keep the current host)",
    )
    async def edit_event(
        self,
        interaction: discord.Interaction,
        event_id: int,
        title: str | None = None,
        notes: str | None = None,
        host: discord.Member | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return
        if not await self._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can edit events.", ephemeral=True)
            return
        if title is None and notes is None and host is None:
            await interaction.response.send_message("Provide at least one field to change.", ephemeral=True)
            return
        if title is not None and not title.strip():
            await interaction.response.send_message("The movie title cannot be empty.", ephemeral=True)
            return
        if title is not None and len(title.strip()) > 200:
            await interaction.response.send_message("Movie titles must be 200 characters or fewer.", ephemeral=True)
            return
        if notes is not None and len(notes) > 1000:
            await interaction.response.send_message("Notes must be 1,000 characters or fewer.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.followup.send(
                "Only scheduled events can be edited with this command. Use `/movie info` to check its status.",
                ephemeral=True,
            )
            return

        new_title = title.strip() if title is not None else event["movie_title"]
        new_notes = notes if notes is not None else event["notes"]
        new_host_id = host.id if host is not None else event["assigned_host_id"]
        await self.bot.database.execute(
            "UPDATE events SET movie_title = ?, notes = ?, assigned_host_id = ?, updated_at_utc = ? "
            "WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (new_title, new_notes, new_host_id, utc_now_iso(), event_id, interaction.guild.id),
        )
        await self._write_audit(
            event_id, interaction.user.id, "EVENT_EDITED",
            f"title={new_title!r}; host={new_host_id}; notes_updated={notes is not None}",
        )
        refreshed = await self.bot.database.fetch_one("SELECT * FROM events WHERE id = ?", (event_id,))
        await self._refresh_scheduled_announcement(interaction.guild, refreshed)
        await self.refresh_schedule(interaction.guild.id)
        await interaction.followup.send(
            f"Movie Night #{event_id} was updated. Its announcement, discussion title, and schedule have been refreshed.",
            ephemeral=True,
        )

    @movie.command(name="reschedule", description="Choose a new date, time, and duration for a scheduled Movie Night")
    async def reschedule_event(self, interaction: discord.Interaction, event_id: int) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return
        if not await self._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can reschedule events.", ephemeral=True)
            return
        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.response.send_message("Only scheduled events can be rescheduled.", ephemeral=True)
            return
        settings = await self._settings(interaction.guild.id)
        timezone_name = settings["timezone"] if settings else event["timezone"]
        await interaction.response.send_message(
            f"Choose the new date for **{event['movie_title']}**:",
            view=CalendarDatePickerView(self, timezone_name, action="reschedule", event_id=event_id),
            ephemeral=True,
        )

    @movie.command(name="remove", description="Cancel and remove a scheduled Movie Night")
    async def remove_event(self, interaction: discord.Interaction, event_id: int, reason: str) -> None:
        await self._cancel_event_action(interaction, event_id, reason)

    async def _refresh_scheduled_announcement(self, guild: discord.Guild, event) -> None:
        if event is None or event["status"] != "SCHEDULED":
            return
        channel_id = event["announcement_channel_id"]
        message_id = event["announcement_message_id"]
        if not channel_id or not message_id:
            log.warning("Scheduled event %s has no announcement reference to refresh", event["id"])
            return
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(channel_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.exception("Could not fetch announcement channel for event %s", event["id"])
                return
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            message = await channel.fetch_message(int(message_id))
            settings = await self._settings(guild.id)
            timezone_name = settings["timezone"] if settings else event["timezone"]
            start = datetime.fromisoformat(event["start_at_utc"])
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            local_start = start.astimezone(ZoneInfo(timezone_name))
            host = guild.get_member(int(event["assigned_host_id"])) if event["assigned_host_id"] else None
            host_text = f"<@{event['assigned_host_id']}>" if event["assigned_host_id"] else "Not assigned"
            embed = discord.Embed(
                title=f"🎬 Movie Night: {event['movie_title']}",
                color=discord.Color.green(),
                description=(
                    f"**When:** {discord.utils.format_dt(local_start, style='F')}\n"
                    f"**Host:** {host_text}\n"
                    f"**Planned duration:** {event['duration_minutes']} minutes\n"
                    f"**Event:** #{event['id']}"
                    + (f"\n**Notes:** {event['notes']}" if event["notes"] else "")
                ),
            )
            if event["imdb_url"]:
                embed.url = event["imdb_url"]
                embed.add_field(name="IMDb", value=f"[View movie details]({event['imdb_url']})", inline=False)
            if event["poster_path"]:
                embed.set_image(url=poster_url(event["poster_path"]))
            rsvp_counts = await self.bot.database.fetch_one(
                "SELECT COUNT(*) AS going FROM rsvps WHERE event_id = ? AND response = 'GOING'",
                (event["id"],),
            )
            going_count = int(rsvp_counts["going"] or 0) if rsvp_counts else 0
            embed.add_field(
                name="Going",
                value=f"{going_count} {'person' if going_count == 1 else 'people'}",
                inline=True,
            )
            embed.set_footer(text="This product uses the TMDB API but is not endorsed or certified by TMDB.")
            await message.edit(embed=embed, view=RSVPView(self.bot, int(event["id"])))
            thread = guild.get_thread(int(event["discussion_thread_id"])) if event["discussion_thread_id"] else None
            if thread is None and event["discussion_thread_id"]:
                try:
                    fetched = await self.bot.fetch_channel(int(event["discussion_thread_id"]))
                    thread = fetched if isinstance(fetched, discord.Thread) else None
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    thread = None
            if isinstance(thread, discord.Thread):
                try:
                    await thread.edit(name=f"{event['movie_title']} · Movie Discussion"[:100])
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Could not rename discussion thread for event %s", event["id"])
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.exception("Could not refresh scheduled announcement for event %s", event["id"])

    @movie.command(name="upcoming", description="Show upcoming scheduled movie nights")
    async def upcoming(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return
        rows = await self.bot.database.fetch_all(
            """SELECT id, movie_title, start_at_utc, timezone, duration_minutes,
                      assigned_host_id, discussion_thread_id
               FROM events
               WHERE guild_id = ? AND status = 'SCHEDULED' AND start_at_utc IS NOT NULL
               ORDER BY start_at_utc ASC LIMIT 10""",
            (interaction.guild_id,),
        )
        if not rows:
            await interaction.response.send_message("There are no upcoming movie nights scheduled yet.", ephemeral=True)
            return

        embed = discord.Embed(title="🎬 Upcoming Movie Nights", color=discord.Color.blurple())
        for event in rows:
            local_start = datetime.fromisoformat(event["start_at_utc"]).astimezone(ZoneInfo(event["timezone"]))
            host_text = f"<@{event['assigned_host_id']}>" if event["assigned_host_id"] else "Not assigned"
            thread_text = (
                f"\n[Movie discussion](https://discord.com/channels/{interaction.guild_id}/{event['discussion_thread_id']})"
                if event["discussion_thread_id"] else ""
            )
            embed.add_field(
                name=f"#{event['id']} · {event['movie_title']}",
                value=(
                    f"{discord.utils.format_dt(local_start, style='F')}\n"
                    f"Duration: {event['duration_minutes']} minutes\nHost: {host_text}{thread_text}"
                ),
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _refresh_control_message(
        self, guild: discord.Guild, event_id: int, status: str, message: discord.Message | None = None
    ) -> None:
        if message is None:
            row = await self.bot.database.fetch_one(
                "SELECT discussion_thread_id, thread_control_message_id FROM events WHERE id = ? AND guild_id = ?",
                (event_id, guild.id),
            )
            if row is None or not row["discussion_thread_id"] or not row["thread_control_message_id"]:
                return
            thread = guild.get_thread(int(row["discussion_thread_id"]))
            if thread is None:
                try:
                    thread = await self.bot.fetch_channel(int(row["discussion_thread_id"]))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    return
            if not isinstance(thread, discord.Thread):
                return
            try:
                message = await thread.fetch_message(int(row["thread_control_message_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        try:
            await message.edit(view=EventControlView(self, event_id, status=status))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.warning("Could not update thread controls for event %s", event_id)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._controls_recovered:
            return
        self._controls_recovered = True
        rows = await self.bot.database.fetch_all(
            "SELECT id, guild_id, status, discussion_thread_id, thread_control_message_id "
            "FROM events WHERE status IN ('SCHEDULED', 'ACTIVE') AND discussion_thread_id IS NOT NULL"
        )
        for row in rows:
            guild = self.bot.get_guild(int(row["guild_id"]))
            if guild is None:
                continue
            thread = guild.get_thread(int(row["discussion_thread_id"]))
            if thread is None:
                try:
                    thread = await self.bot.fetch_channel(int(row["discussion_thread_id"]))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue
            if not isinstance(thread, discord.Thread):
                continue
            control_id = row["thread_control_message_id"]
            if control_id:
                continue
            try:
                control_message = await thread.send(
                    content=(f"🎛️ **Movie Night #{row['id']} host controls**\n"
                             "The assigned host can start or end this event here. Organizers can cancel it."),
                    view=EventControlView(self, int(row["id"]), status=row["status"]),
                )
                await self.bot.database.execute(
                    "UPDATE events SET thread_control_message_id = ?, updated_at_utc = ? WHERE id = ?",
                    (control_message.id, utc_now_iso(), row["id"]),
                )
                self.bot.add_view(EventControlView(self, int(row["id"])), message_id=control_message.id)
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not create host controls in discussion thread for event %s", row["id"])

        # Repair announcement/schedule messages if the process stopped between
        # committing an event status and editing its Discord messages.
        repair_rows = await self.bot.database.fetch_all(
            "SELECT * FROM events WHERE status IN ('ACTIVE', 'COMPLETED', 'CANCELLED') "
            "AND announcement_message_id IS NOT NULL"
        )
        for event in repair_rows:
            guild = self.bot.get_guild(int(event["guild_id"]))
            if guild is None:
                continue
            try:
                await self._update_announcement_status(guild, event, event["status"])
            except Exception:
                log.exception("Could not repair announcement for event %s", event["id"])

        guild_rows = await self.bot.database.fetch_all(
            "SELECT guild_id FROM guild_settings WHERE schedule_channel_id IS NOT NULL"
        )
        for row in guild_rows:
            try:
                await self.refresh_schedule(int(row["guild_id"]))
            except Exception:
                log.exception("Could not refresh schedule for guild %s", row["guild_id"])

    @movie.command(name="start", description="Start your assigned Movie Night")
    async def start_event(self, interaction: discord.Interaction, event_id: int) -> None:
        await self._start_event_action(interaction, event_id)

    async def _start_event_action(self, interaction: discord.Interaction, event_id: int) -> None:
        if interaction.guild_id is None or interaction.guild is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return

        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (event_id, interaction.guild_id),
        )
        if event is None:
            await interaction.response.send_message("That event is not currently scheduled.", ephemeral=True)
            return
        if int(event["assigned_host_id"] or 0) != interaction.user.id:
            await interaction.response.send_message("Only the assigned host can start this Movie Night.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        voice_channel = guild.get_channel(int(event["voice_channel_id"])) if event["voice_channel_id"] else None
        if event["voice_channel_id"] and not isinstance(voice_channel, discord.StageChannel):
            try:
                fetched = await self.bot.fetch_channel(int(event["voice_channel_id"]))
                voice_channel = fetched if isinstance(fetched, discord.StageChannel) else None
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                voice_channel = None

        if not isinstance(voice_channel, discord.StageChannel):
            await self.bot.database.execute(
                "UPDATE events SET voice_channel_id = NULL, voice_channel_created_at_utc = NULL, "
                "empty_since_utc = NULL, updated_at_utc = ? WHERE id = ? AND status = 'SCHEDULED'",
                (utc_now_iso(), event_id),
            )
            runtime = self.bot.get_cog("EventRuntime")
            if runtime is None:
                await interaction.followup.send(
                    "The event runtime is unavailable, so I couldn't open the Stage Channel. The movie was not started.",
                    ephemeral=True,
                )
                return
            try:
                await runtime.create_event_voice_channel(event)
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not create the Stage Channel while starting event %s", event_id)

            refreshed = await self.bot.database.fetch_one(
                "SELECT * FROM events WHERE id = ? AND guild_id = ?",
                (event_id, interaction.guild_id),
            )
            if refreshed and refreshed["voice_channel_id"]:
                candidate = guild.get_channel(int(refreshed["voice_channel_id"]))
                if not isinstance(candidate, discord.StageChannel):
                    try:
                        fetched = await self.bot.fetch_channel(int(refreshed["voice_channel_id"]))
                        candidate = fetched if isinstance(fetched, discord.StageChannel) else None
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        candidate = None
                voice_channel = candidate

        if not isinstance(voice_channel, discord.StageChannel):
            await interaction.followup.send(
                "I couldn't verify that the Movie Night Stage Channel is open. The event was not started, and no RSVP ping was sent. Check the bot's Manage Channels permission and try again.",
                ephemeral=True,
            )
            return

        # Opening the Stage happens only when the assigned host starts the event.
        # The channel-level host overwrite was applied when the channel was created.
        try:
            instance = getattr(voice_channel, "instance", None)
            if instance is None:
                await voice_channel.create_instance(
                    topic=event["movie_title"],
                    privacy_level=discord.PrivacyLevel.guild_only,
                    send_start_notification=False,
                )
            else:
                await instance.edit(topic=event["movie_title"])
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Could not open Stage instance for event %s", event_id)
            await interaction.followup.send(
                "I created the Stage Channel, but Discord wouldn't let me open the Stage. "
                "The event was not started. Check the bot's Manage Channels permission.",
                ephemeral=True,
            )
            return

        now = utc_now_iso()
        empty_since = now if not voice_channel.members else None
        changed = await self.bot.database.execute(
            "UPDATE events SET status = 'ACTIVE', actual_start_at_utc = ?, empty_since_utc = ?, "
            "updated_at_utc = ? WHERE id = ? AND status = 'SCHEDULED'",
            (now, empty_since, now, event_id),
        )
        if not changed:
            await interaction.followup.send("This event was already started or changed by another action.", ephemeral=True)
            return

        await self._write_audit(event_id, interaction.user.id, "EVENT_STARTED")
        refreshed_event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ?", (event_id,)
        )
        if refreshed_event is not None:
            try:
                await self._notify_rsvps_when_started(guild, refreshed_event)
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not send RSVP start notification for event %s", event_id)
            await self._update_announcement_status(guild, refreshed_event, "ACTIVE")
        await self.refresh_schedule(interaction.guild_id)
        await self._refresh_control_message(guild, event_id, "ACTIVE", interaction.message)
        await interaction.followup.send(
            f"🎬 **{event['movie_title']}** is now marked as started. The Stage Channel is open. Remember to start your Discord screen share manually.",
            ephemeral=True,
        )

    @movie.command(name="end", description="End your assigned Movie Night")
    async def end_event(self, interaction: discord.Interaction, event_id: int) -> None:
        await self._end_event_action(interaction, event_id)

    async def _end_event_action(self, interaction: discord.Interaction, event_id: int) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return
        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'ACTIVE'",
            (event_id, interaction.guild_id),
        )
        if event is None:
            await interaction.response.send_message("That event is not currently active.", ephemeral=True)
            return
        if int(event["assigned_host_id"] or 0) != interaction.user.id:
            await interaction.response.send_message("Only the assigned host can end this Movie Night.", ephemeral=True)
            return
        now = utc_now_iso()
        await self.bot.database.execute(
            "UPDATE events SET status = 'COMPLETED', actual_end_at_utc = ?, empty_since_utc = ?, updated_at_utc = ? WHERE id = ? AND status = 'ACTIVE'",
            (now, now, now, event_id),
        )
        await self._write_audit(event_id, interaction.user.id, "EVENT_ENDED")
        refreshed_event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ?", (event_id,)
        )
        await self._update_announcement_status(interaction.guild, refreshed_event or event, "COMPLETED")
        await self.refresh_schedule(interaction.guild_id)
        await self._refresh_control_message(interaction.guild, event_id, "COMPLETED", interaction.message)
        await interaction.response.send_message(
            "The event is marked complete. Its temporary Stage Channel will be deleted after it has been empty for one minute.",
            ephemeral=True,
        )

    @movie.command(name="cancel", description="Cancel a scheduled Movie Night")
    async def cancel_event(self, interaction: discord.Interaction, event_id: int, reason: str) -> None:
        await self._cancel_event_action(interaction, event_id, reason)

    async def _cancel_event_action(self, interaction: discord.Interaction, event_id: int, reason: str) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this command inside your server.", ephemeral=True)
            return
        if not await self._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can cancel scheduled events.", ephemeral=True)
            return

        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.response.send_message("That event is not currently scheduled.", ephemeral=True)
            return

        now = utc_now_iso()
        changed = await self.bot.database.execute(
            "UPDATE events SET status = 'CANCELLED', empty_since_utc = CASE "
            "WHEN voice_channel_id IS NOT NULL THEN ? ELSE empty_since_utc END, updated_at_utc = ? "
            "WHERE id = ? AND status = 'SCHEDULED'",
            (now, now, event_id),
        )
        if not changed:
            await interaction.response.send_message("This event was already changed by another action.", ephemeral=True)
            return

        await self._write_audit(event_id, interaction.user.id, "EVENT_CANCELLED", reason.strip())
        refreshed_event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ?", (event_id,)
        )
        if refreshed_event is not None:
            await self._update_announcement_status(
                interaction.guild, refreshed_event, "CANCELLED", reason
            )

        if event["discussion_thread_id"]:
            thread = interaction.guild.get_thread(int(event["discussion_thread_id"]))
            if thread is None:
                try:
                    fetched = await self.bot.fetch_channel(int(event["discussion_thread_id"]))
                    thread = fetched if isinstance(fetched, discord.Thread) else None
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    thread = None
            if isinstance(thread, discord.Thread):
                try:
                    await thread.send("This Movie Night has been cancelled. The discussion is now closed.")
                    await self._refresh_control_message(interaction.guild, event_id, "CANCELLED")
                    await thread.edit(archived=True, locked=True)
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Could not close discussion thread for event %s", event_id)

        if event["voice_channel_id"]:
            voice = interaction.guild.get_channel(int(event["voice_channel_id"]))
            if voice is None:
                try:
                    fetched = await self.bot.fetch_channel(int(event["voice_channel_id"]))
                    voice = fetched if isinstance(fetched, discord.StageChannel) else None
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    voice = None
            if isinstance(voice, discord.StageChannel) and not voice.members:
                try:
                    await voice.delete(reason=f"Cancelled Movie Night #{event_id}")
                    await self.bot.database.execute(
                        "UPDATE events SET voice_channel_id = NULL, empty_since_utc = NULL, "
                        "updated_at_utc = ? WHERE id = ?",
                        (utc_now_iso(), event_id),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Could not delete Stage Channel for cancelled event %s", event_id)
            elif not isinstance(voice, discord.StageChannel):
                await self.bot.database.execute(
                    "UPDATE events SET voice_channel_id = NULL, empty_since_utc = NULL, "
                    "updated_at_utc = ? WHERE id = ?",
                    (utc_now_iso(), event_id),
                )

        await self.refresh_schedule(interaction.guild.id)
        await interaction.response.send_message(
            f"Movie Night #{event_id} was cancelled. Its original announcement was updated. Any occupied Stage Channel will be cleaned up after everyone leaves.",
            ephemeral=True,
        )

    async def submit_proposal(
        self,
        interaction: discord.Interaction,
        title: str,
        date_value: str,
        time_value: str,
        duration_value: str,
        notes: str,
        imdb_url: str,
    ) -> None:
        assert interaction.guild is not None
        settings = await self._settings(interaction.guild.id)
        if settings is None or not settings["review_channel_id"]:
            await interaction.response.send_message("The review channel is not configured.", ephemeral=True)
            return
        try:
            duration = int(duration_value.strip())
            if not 30 <= duration <= 360:
                raise ValueError
            proposed_start = parse_local_start(date_value, time_value, settings["timezone"])
        except ValueError as exc:
            message = str(exc) or "Duration must be a whole number from 30 to 360 minutes."
            await interaction.response.send_message(message, ephemeral=True)
            return

        imdb_url = imdb_url.strip()
        imdb_id = extract_imdb_id(imdb_url) if imdb_url else None
        if imdb_url and not imdb_id:
            await interaction.response.send_message(
                "Please use an IMDb title link such as https://www.imdb.com/title/tt0133093/ or leave it blank.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        metadata = await self._lookup_imdb_movie(imdb_id) if imdb_id else None
        metadata = metadata or {}
        event_id = await self.bot.database.insert(
            """INSERT INTO events (
                   guild_id, movie_title, submitter_id, status, proposed_start_at_utc,
                   timezone, duration_minutes, proposed_duration_minutes, notes,
                   imdb_id, imdb_url, tmdb_id, poster_path, metadata_title,
                   created_at_utc, updated_at_utc
               ) VALUES (?, ?, ?, 'PENDING_APPROVAL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                interaction.guild.id, title.strip(), interaction.user.id,
                proposed_start.isoformat(), settings["timezone"], duration, duration,
                notes.strip() or None, imdb_id, imdb_url or None,
                metadata.get("tmdb_id"), metadata.get("poster_path"),
                metadata.get("metadata_title"), utc_now_iso(), utc_now_iso(),
            ),
        )

        review_channel = interaction.guild.get_channel(int(settings["review_channel_id"]))
        if not isinstance(review_channel, discord.TextChannel):
            await self.bot.database.execute(
                "UPDATE events SET status = 'CANCELLED', updated_at_utc = ? WHERE id = ?",
                (utc_now_iso(), event_id),
            )
            await interaction.followup.send(
                "I couldn't find the configured review channel. Ask an administrator to run `/movie configure` again.",
                ephemeral=True,
            )
            return

        local_proposal = proposed_start.astimezone(ZoneInfo(settings["timezone"]))
        embed = discord.Embed(
            title=f"🎬 Movie suggestion #{event_id}: {title.strip()}",
            color=discord.Color.orange(),
            description=(
                f"**Submitted by:** {interaction.user.mention}\n"
                f"**Proposed date:** {discord.utils.format_dt(local_proposal, style='F')}\n"
                f"**Proposed duration:** {duration} minutes"
            ),
        )
        if notes.strip():
            embed.add_field(name="Notes", value=notes.strip()[:1024], inline=False)
        if imdb_url:
            embed.add_field(name="IMDb", value=f"[View IMDb title]({imdb_url})", inline=False)
        if metadata.get("metadata_title"):
            embed.add_field(name="IMDb match", value=metadata["metadata_title"][:200], inline=True)
        if metadata.get("poster_path"):
            embed.set_image(url=poster_url(metadata.get("poster_path")))
        if imdb_url:
            embed.set_footer(text="This product uses the TMDB API but is not endorsed or certified by TMDB.")
        elif imdb_url and not getattr(self.bot.settings, "tmdb_api_token", ""):
            embed.add_field(name="Poster", value="Not available: TMDB API token is not configured.", inline=False)
        elif imdb_url:
            embed.add_field(name="Poster", value="Poster lookup unavailable. The submission was still accepted.", inline=False)
        submission_role_id = settings["submission_ping_role_id"]
        submission_role = (
            interaction.guild.get_role(int(submission_role_id))
            if submission_role_id else None
        )
        submission_content = submission_role.mention if submission_role else None
        allowed_mentions = (
            discord.AllowedMentions(roles=[submission_role], users=False, everyone=False)
            if submission_role else discord.AllowedMentions.none()
        )
        message = await review_channel.send(
            content=submission_content,
            embed=embed,
            view=ProposalReviewView(self, event_id),
            allowed_mentions=allowed_mentions,
        )
        await self.bot.database.execute(
            "UPDATE events SET proposal_message_id = ?, updated_at_utc = ? WHERE id = ?",
            (message.id, utc_now_iso(), event_id),
        )
        await self._write_audit(event_id, interaction.user.id, "PROPOSAL_SUBMITTED", title.strip())
        await interaction.followup.send(
            f"Your suggestion **{title.strip()}** was sent to the organizers for review. Proposal #{event_id}."
            + (" The poster was attached." if metadata.get("poster_path") else ""),
            ephemeral=True,
        )

    async def schedule_event(
        self,
        interaction: discord.Interaction,
        event_id: int,
        host: discord.Member,
        date_value: str,
        time_value: str,
        duration: int,
    ) -> None:
        assert interaction.guild is not None
        if not 30 <= duration <= 360:
            await interaction.followup.send("Duration must be between 30 and 360 minutes.", ephemeral=True)
            return
        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'PENDING_APPROVAL'",
            (event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.followup.send("That proposal is no longer pending.", ephemeral=True)
            return
        settings = await self._settings(interaction.guild.id)
        if settings is None or not settings["announcements_channel_id"]:
            await interaction.followup.send("The announcements channel is not configured.", ephemeral=True)
            return
        try:
            start_utc = parse_local_start(date_value, time_value, settings["timezone"])
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        now = utc_now_iso()
        end_utc = start_utc.timestamp() + duration * 60
        scheduled_end = datetime.fromtimestamp(end_utc, tz=timezone.utc).isoformat()
        await self.bot.database.execute(
            """UPDATE events SET status = 'SCHEDULED', approved_by = ?, assigned_host_id = ?,
                   start_at_utc = ?, duration_minutes = ?, scheduled_end_at_utc = ?, updated_at_utc = ?
               WHERE id = ?""",
            (interaction.user.id, host.id, start_utc.isoformat(), duration, scheduled_end, now, event_id),
        )
        await self._write_audit(event_id, interaction.user.id, "EVENT_SCHEDULED", f"Host: {host.id}; duration: {duration}")

        announcement_channel = interaction.guild.get_channel(int(settings["announcements_channel_id"]))
        if not isinstance(announcement_channel, discord.TextChannel):
            await interaction.followup.send(
                "The announcement channel could not be found. The event was scheduled in the database, but the announcement could not be posted.",
                ephemeral=True,
            )
            return

        local_start = start_utc.astimezone(ZoneInfo(settings["timezone"]))
        embed = discord.Embed(
            title=f"🎬 Movie Night: {event['movie_title']}",
            color=discord.Color.green(),
            description=(
                f"**When:** {discord.utils.format_dt(local_start, style='F')}\n"
                f"**Host:** {host.mention}\n"
                f"**Planned duration:** {duration} minutes\n"
                f"**Event:** #{event_id}"
            ),
        )
        if event["imdb_url"]:
            embed.url = event["imdb_url"]
            embed.add_field(name="IMDb", value=f"[View movie details]({event['imdb_url']})", inline=False)
        if event["poster_path"]:
            embed.set_image(url=poster_url(event["poster_path"]))
        embed.add_field(name="Going", value="0 people", inline=True)
        embed.set_footer(text="This product uses the TMDB API but is not endorsed or certified by TMDB.")
        scheduled_role_id = settings["scheduled_ping_role_id"]
        scheduled_role = (
            interaction.guild.get_role(int(scheduled_role_id))
            if scheduled_role_id else None
        )
        announcement_content = "A new Movie Night has been officially scheduled!"
        if scheduled_role:
            announcement_content = f"{scheduled_role.mention} {announcement_content}"
        allowed_mentions = (
            discord.AllowedMentions(roles=[scheduled_role], users=False, everyone=False)
            if scheduled_role else discord.AllowedMentions.none()
        )
        announcement = await announcement_channel.send(
            content=announcement_content,
            embed=embed,
            view=RSVPView(self.bot, event_id),
            allowed_mentions=allowed_mentions,
        )
        self.bot.add_view(RSVPView(self.bot, event_id))
        thread = await announcement.create_thread(
            name=f"{event['movie_title']} · Movie Discussion"[:100],
            auto_archive_duration=1440,
            reason=f"Discussion thread for scheduled Movie Night #{event_id}",
        )
        control_message = await thread.send(
            content=(f"🎛️ **Movie Night #{event_id} host controls**\n"
                     "The assigned host can start or end this event here. Organizers can cancel it."),
            view=EventControlView(self, event_id, status="SCHEDULED"),
        )
        await self.bot.database.execute(
            "UPDATE events SET announcement_message_id = ?, announcement_channel_id = ?, discussion_thread_id = ?, "
            "thread_control_message_id = ?, updated_at_utc = ? WHERE id = ?",
            (announcement.id, announcement_channel.id, thread.id, control_message.id, utc_now_iso(), event_id),
        )
        self.bot.add_view(EventControlView(self, event_id), message_id=control_message.id)
        await self.refresh_schedule(interaction.guild.id)

        if event["proposal_message_id"]:
            try:
                review_channel = interaction.guild.get_channel(int(settings["review_channel_id"]))
                if isinstance(review_channel, discord.TextChannel):
                    proposal_message = await review_channel.fetch_message(int(event["proposal_message_id"]))
                    await proposal_message.edit(view=ProposalClosedView())
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.warning("Could not update review message for event %s", event_id)

        await interaction.followup.send(
            f"**{event['movie_title']}** is now scheduled. Announcement posted in {announcement_channel.mention}, "
            f"and its public discussion thread is {thread.mention}.",
            ephemeral=True,
        )

    async def reject_event(self, interaction: discord.Interaction, event_id: int, reason: str) -> None:
        assert interaction.guild is not None
        event = await self.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'PENDING_APPROVAL'",
            (event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.response.send_message("That proposal is no longer pending.", ephemeral=True)
            return
        await self.bot.database.execute(
            "UPDATE events SET status = 'REJECTED', approved_by = ?, rejection_reason = ?, updated_at_utc = ? WHERE id = ?",
            (interaction.user.id, reason.strip() or None, utc_now_iso(), event_id),
        )
        await self._write_audit(event_id, interaction.user.id, "PROPOSAL_REJECTED", reason.strip() or None)
        if event["proposal_message_id"]:
            settings = await self._settings(interaction.guild.id)
            if settings and settings["review_channel_id"]:
                try:
                    channel = interaction.guild.get_channel(int(settings["review_channel_id"]))
                    if isinstance(channel, discord.TextChannel):
                        message = await channel.fetch_message(int(event["proposal_message_id"]))
                        await message.edit(view=ProposalClosedView())
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log.warning("Could not close rejected proposal message %s", event_id)
        await interaction.response.send_message(f"Proposal #{event_id} was rejected.", ephemeral=True)

    async def refresh_schedule(self, guild_id: int) -> None:
        settings = await self._settings(guild_id)
        if settings is None or not settings["schedule_channel_id"]:
            return
        channel = self.bot.get_channel(int(settings["schedule_channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(settings["schedule_channel_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.warning("Could not access schedule channel for guild %s", guild_id)
                return
        if not isinstance(channel, discord.TextChannel):
            return

        active_rows = await self.bot.database.fetch_all(
            """SELECT id, movie_title, start_at_utc, timezone, duration_minutes,
                      assigned_host_id, discussion_thread_id, poster_path
               FROM events WHERE guild_id = ? AND status = 'ACTIVE'
               ORDER BY actual_start_at_utc ASC""",
            (guild_id,),
        )
        upcoming_rows = await self.bot.database.fetch_all(
            """SELECT id, movie_title, start_at_utc, timezone, duration_minutes,
                      assigned_host_id, discussion_thread_id, poster_path
               FROM events WHERE guild_id = ? AND status = 'SCHEDULED' AND start_at_utc IS NOT NULL
               ORDER BY start_at_utc ASC""",
            (guild_id,),
        )

        # Discord allows up to 10 embeds in one message. Use one compact embed
        # per event so each movie can have its own poster thumbnail beside its details.
        embeds = [discord.Embed(
            title="🎬 Movie Night Schedule",
            color=discord.Color.blurple(),
            description="Currently active movies and upcoming scheduled Movie Nights.",
        )]
        event_rows = [(event, True) for event in active_rows] + [(event, False) for event in upcoming_rows]
        visible_rows = event_rows[:9]

        if not visible_rows:
            embeds[0].add_field(
                name="Movie Nights",
                value="No movies are currently active or scheduled.",
                inline=False,
            )
        else:
            for event, is_active in visible_rows:
                host = f"<@{event['assigned_host_id']}>" if event["assigned_host_id"] else "Not assigned"
                discussion = (
                    f"\n[Join the discussion](https://discord.com/channels/{guild_id}/{event['discussion_thread_id']})"
                    if event["discussion_thread_id"] else ""
                )
                if is_active:
                    name = f"🟢 LIVE · {event['movie_title']} · #{event['id']}"
                    details = f"**Status:** Currently playing\n**Host:** {host}\n**Planned duration:** {event['duration_minutes']} minutes{discussion}"
                    color = discord.Color.green()
                else:
                    local_start = datetime.fromisoformat(event["start_at_utc"]).astimezone(ZoneInfo(event["timezone"]))
                    name = f"📅 {event['movie_title']} · #{event['id']}"
                    details = (
                        f"**When:** {discord.utils.format_dt(local_start, style='F')}\n"
                        f"**Host:** {host}\n**Duration:** {event['duration_minutes']} minutes{discussion}"
                    )
                    color = discord.Color.blurple()

                item_embed = discord.Embed(title=name, description=details, color=color)
                image = poster_url(event["poster_path"])
                if image:
                    item_embed.set_thumbnail(url=image)
                embeds.append(item_embed)

        if len(event_rows) > len(visible_rows):
            embeds[0].add_field(
                name="More scheduled movies",
                value=f"Showing {len(visible_rows)} of {len(event_rows)} events. Use `/movie upcoming` for the full list.",
                inline=False,
            )
        embeds[0].set_footer(text=f"Last updated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")

        message_id = settings["schedule_message_id"]
        message = None
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
            except discord.NotFound:
                message = None
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not fetch schedule message in guild %s", guild_id)
                return
        if message is None:
            message = await channel.send(embeds=embeds)
            await self.bot.database.execute(
                "UPDATE guild_settings SET schedule_message_id = ? WHERE guild_id = ?",
                (message.id, guild_id),
            )
        else:
            await message.edit(embeds=embeds)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild_rows = await self.bot.database.fetch_all(
            "SELECT guild_id FROM guild_settings WHERE schedule_channel_id IS NOT NULL"
        )
        for row in guild_rows:
            guild_id = int(row["guild_id"])
            if guild_id not in self._refreshed_guilds:
                try:
                    await self.refresh_schedule(guild_id)
                    self._refreshed_guilds.add(guild_id)
                except discord.HTTPException:
                    log.exception("Failed to refresh schedule for guild %s", guild_id)


class EventControlView(discord.ui.View):
    def __init__(self, cog: EventCommands, event_id: int, status: str = "SCHEDULED") -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.event_id = event_id

        start_button = discord.ui.Button(
            label="Start", emoji="▶️", style=discord.ButtonStyle.success,
            custom_id=f"movie:event:start:{event_id}", disabled=status != "SCHEDULED", row=0,
        )
        end_button = discord.ui.Button(
            label="End", emoji="⏹️", style=discord.ButtonStyle.primary,
            custom_id=f"movie:event:end:{event_id}", disabled=status != "ACTIVE", row=0,
        )
        cancel_button = discord.ui.Button(
            label="Cancel", emoji="🛑", style=discord.ButtonStyle.danger,
            custom_id=f"movie:event:cancel:{event_id}",
            disabled=status != "SCHEDULED", row=0,
        )
        info_button = discord.ui.Button(
            label="Info", emoji="ℹ️", style=discord.ButtonStyle.secondary,
            custom_id=f"movie:event:info:{event_id}", row=1,
        )
        edit_button = discord.ui.Button(
            label="Edit", emoji="✏️", style=discord.ButtonStyle.secondary,
            custom_id=f"movie:event:edit:{event_id}", disabled=status != "SCHEDULED", row=1,
        )
        reschedule_button = discord.ui.Button(
            label="Reschedule", emoji="📅", style=discord.ButtonStyle.secondary,
            custom_id=f"movie:event:reschedule:{event_id}", disabled=status != "SCHEDULED", row=1,
        )

        start_button.callback = self.start_callback
        end_button.callback = self.end_callback
        cancel_button.callback = self.cancel_callback
        info_button.callback = self.info_callback
        edit_button.callback = self.edit_callback
        reschedule_button.callback = self.reschedule_callback

        for button in (start_button, end_button, cancel_button, info_button, edit_button, reschedule_button):
            self.add_item(button)

    async def start_callback(self, interaction: discord.Interaction) -> None:
        await self.cog._start_event_action(interaction, self.event_id)

    async def end_callback(self, interaction: discord.Interaction) -> None:
        await self.cog._end_event_action(interaction, self.event_id)

    async def cancel_callback(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message(
                "Only Movie Night organizers can cancel scheduled events.", ephemeral=True
            )
            return
        await interaction.response.send_modal(CancelEventModal(self.cog, self.event_id))

    async def info_callback(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message(
                "Only Movie Night organizers can view event details.", ephemeral=True
            )
            return
        event = await self.cog.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ?",
            (self.event_id, interaction.guild_id),
        )
        if event is None:
            await interaction.response.send_message("I couldn't find that Movie Night.", ephemeral=True)
            return
        rsvps = await self.cog.bot.database.fetch_all(
            "SELECT user_id, response FROM rsvps WHERE event_id = ? ORDER BY updated_at_utc",
            (self.event_id,),
        )
        going = [int(row["user_id"]) for row in rsvps if row["response"] == "GOING"]
        not_going = sum(1 for row in rsvps if row["response"] == "NOT_GOING")
        settings = await self.cog._settings(interaction.guild_id)
        timezone_name = event["timezone"] or (settings["timezone"] if settings else "America/New_York")
        start_value = event["start_at_utc"] or event["proposed_start_at_utc"]
        if start_value:
            start = datetime.fromisoformat(start_value)
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            when = discord.utils.format_dt(start.astimezone(ZoneInfo(timezone_name)), style="F")
        else:
            when = "Not scheduled"
        host = f"<@{event['assigned_host_id']}>" if event["assigned_host_id"] else "Not assigned"
        embed = discord.Embed(
            title=f"🎬 {event['movie_title']} · #{self.event_id}",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Status", value=event["status"].replace("_", " ").title(), inline=True)
        embed.add_field(name="Host", value=host, inline=True)
        embed.add_field(name="When", value=when, inline=False)
        embed.add_field(name="Duration", value=f"{event['duration_minutes']} minutes", inline=True)
        embed.add_field(name="RSVPs", value=f"Going: {len(going)} · Can't go: {not_going}", inline=True)
        if event["notes"]:
            embed.add_field(name="Notes", value=event["notes"][:1024], inline=False)
        if going:
            mentions = ", ".join(f"<@{user_id}>" for user_id in going[:30])
            if len(going) > 30:
                mentions += f" and {len(going) - 30} more"
            embed.add_field(name="Going members", value=mentions[:1024], inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def edit_callback(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message(
                "Only Movie Night organizers can edit events.", ephemeral=True
            )
            return
        await interaction.response.send_modal(EventEditModal(self.cog, self.event_id))

    async def reschedule_callback(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message(
                "Only Movie Night organizers can reschedule events.", ephemeral=True
            )
            return
        event = await self.cog.bot.database.fetch_one(
            "SELECT timezone FROM events WHERE id = ? AND guild_id = ?",
            (self.event_id, interaction.guild_id),
        )
        settings = await self.cog._settings(interaction.guild_id or 0)
        timezone_name = settings["timezone"] if settings else (event["timezone"] if event else "America/New_York")
        await interaction.response.send_message(
            "Choose the new date:",
            view=CalendarDatePickerView(self.cog, timezone_name, action="reschedule", event_id=self.event_id),
            ephemeral=True,
        )


class EventEditModal(discord.ui.Modal, title="Edit Movie Night"):
    title_value = discord.ui.TextInput(
        label="New movie title (blank keeps current)", required=False, max_length=200,
    )
    notes_value = discord.ui.TextInput(
        label="Notes (blank keeps, CLEAR removes)", required=False,
        style=discord.TextStyle.paragraph, max_length=1000,
    )
    host_value = discord.ui.TextInput(
        label="Host user ID or mention (NONE unassigns)", required=False, max_length=40,
    )

    def __init__(self, cog: EventCommands, event_id: int) -> None:
        super().__init__()
        self.cog = cog
        self.event_id = event_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not await self.cog._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can edit events.", ephemeral=True)
            return
        event = await self.cog.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (self.event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.response.send_message("Only scheduled events can be edited.", ephemeral=True)
            return

        title = str(self.title_value.value).strip()
        notes_input = str(self.notes_value.value)
        host_input = str(self.host_value.value).strip()
        if not title and not notes_input and not host_input:
            await interaction.response.send_message("No changes were entered.", ephemeral=True)
            return

        new_title = title or event["movie_title"]
        new_notes = event["notes"]
        if notes_input:
            new_notes = None if notes_input.strip().upper() == "CLEAR" else notes_input
        new_host_id = event["assigned_host_id"]
        if host_input:
            if host_input.upper() == "NONE":
                new_host_id = None
            else:
                match = re.fullmatch(r"<@!?(\d+)>", host_input)
                raw_id = match.group(1) if match else host_input
                if not raw_id.isdigit():
                    await interaction.response.send_message(
                        "Enter a numeric Discord user ID, a user mention, or NONE.", ephemeral=True
                    )
                    return
                member = interaction.guild.get_member(int(raw_id))
                if member is None:
                    try:
                        member = await interaction.guild.fetch_member(int(raw_id))
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        member = None
                if member is None:
                    await interaction.response.send_message(
                        "I couldn't find that member in this server.", ephemeral=True
                    )
                    return
                new_host_id = member.id

        await interaction.response.defer(ephemeral=True)
        await self.cog.bot.database.execute(
            "UPDATE events SET movie_title = ?, notes = ?, assigned_host_id = ?, updated_at_utc = ? "
            "WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (new_title, new_notes, new_host_id, utc_now_iso(), self.event_id, interaction.guild.id),
        )
        await self.cog._write_audit(
            self.event_id, interaction.user.id, "EVENT_EDITED",
            f"title={new_title!r}; host={new_host_id}; notes_updated={bool(notes_input)}",
        )
        refreshed = await self.cog.bot.database.fetch_one("SELECT * FROM events WHERE id = ?", (self.event_id,))
        await self.cog._refresh_scheduled_announcement(interaction.guild, refreshed)
        await self.cog.refresh_schedule(interaction.guild.id)
        await interaction.followup.send(
            f"Movie Night #{self.event_id} was updated.", ephemeral=True
        )


class EventRescheduleModal(discord.ui.Modal, title="Reschedule Movie Night"):
    time_value = discord.ui.TextInput(
        label="New time (24-hour HH:MM)", placeholder="19:30", max_length=5,
    )
    duration_value = discord.ui.TextInput(
        label="Duration in minutes (30-360)", placeholder="120", max_length=3,
    )

    def __init__(self, cog: EventCommands, event_id: int, date_value: str) -> None:
        super().__init__()
        self.cog = cog
        self.event_id = event_id
        self.date_value = date_value

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not await self.cog._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can reschedule events.", ephemeral=True)
            return
        event = await self.cog.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (self.event_id, interaction.guild.id),
        )
        if event is None:
            await interaction.response.send_message("Only scheduled events can be rescheduled.", ephemeral=True)
            return
        duration_text = str(self.duration_value.value).strip()
        if not duration_text.isdigit() or not 30 <= int(duration_text) <= 360:
            await interaction.response.send_message("Duration must be between 30 and 360 minutes.", ephemeral=True)
            return
        settings = await self.cog._settings(interaction.guild.id)
        timezone_name = settings["timezone"] if settings else event["timezone"]
        try:
            start_utc = parse_local_start(self.date_value, str(self.time_value.value).strip(), timezone_name)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        duration = int(duration_text)
        await interaction.response.defer(ephemeral=True)
        end_utc = datetime.fromtimestamp(start_utc.timestamp() + duration * 60, tz=timezone.utc).isoformat()
        now = utc_now_iso()
        await self.cog.bot.database.execute(
            "UPDATE events SET start_at_utc = ?, scheduled_end_at_utc = ?, duration_minutes = ?, "
            "planned_end_notified_at_utc = NULL, updated_at_utc = ? "
            "WHERE id = ? AND guild_id = ? AND status = 'SCHEDULED'",
            (start_utc.isoformat(), end_utc, duration, now, self.event_id, interaction.guild.id),
        )
        await self.cog.bot.database.execute(
            "DELETE FROM event_notifications WHERE event_id = ? AND notification_key IN ('reminder_30', 'reminder_10')",
            (self.event_id,),
        )
        await self.cog._write_audit(self.event_id, interaction.user.id, "EVENT_RESCHEDULED", f"start={start_utc.isoformat()}; duration={duration}")
        refreshed = await self.cog.bot.database.fetch_one("SELECT * FROM events WHERE id = ?", (self.event_id,))
        await self.cog._refresh_scheduled_announcement(interaction.guild, refreshed)
        await self.cog.refresh_schedule(interaction.guild.id)
        local_start = start_utc.astimezone(ZoneInfo(timezone_name))
        await interaction.followup.send(
            f"Movie Night #{self.event_id} rescheduled to {discord.utils.format_dt(local_start, style='F')} for {duration} minutes. Reminders were reset.",
            ephemeral=True,
        )


class CancelEventModal(discord.ui.Modal, title="Cancel Movie Night"):
    reason = discord.ui.TextInput(
        label="Cancellation reason", placeholder="Why is this movie night being cancelled?",
        required=True, style=discord.TextStyle.paragraph, max_length=500,
    )

    def __init__(self, cog: EventCommands, event_id: int) -> None:
        super().__init__()
        self.cog = cog
        self.event_id = event_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog._cancel_event_action(interaction, self.event_id, str(self.reason.value))


class ProposalModal(discord.ui.Modal, title="Submit a Movie Suggestion"):
    movie_title = discord.ui.TextInput(label="Movie title", placeholder="Movie name", max_length=100)
    imdb_url = discord.ui.TextInput(
        label="IMDb link (optional)", placeholder="https://www.imdb.com/title/tt0133093/",
        required=False, max_length=200,
    )
    proposed_time = discord.ui.TextInput(label="Preferred time (24-hour HH:MM)", placeholder="19:30", max_length=5)
    duration = discord.ui.TextInput(label="Estimated duration in minutes", placeholder="120", max_length=3)
    notes = discord.ui.TextInput(
        label="Notes (optional)", placeholder="Anything organizers should know", required=False,
        style=discord.TextStyle.paragraph, max_length=500,
    )

    def __init__(self, cog: EventCommands, date_value: str) -> None:
        super().__init__()
        self.cog = cog
        self.date_value = date_value

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.submit_proposal(
            interaction, str(self.movie_title.value), self.date_value,
            str(self.proposed_time.value), str(self.duration.value),
            str(self.notes.value), str(self.imdb_url.value),
        )


class CalendarDatePickerView(discord.ui.View):
    """Ephemeral month/day selector used by submission, approval, and rescheduling."""

    def __init__(
        self, cog: EventCommands, timezone_name: str, action: str,
        event_id: int | None = None, year: int | None = None, month: int | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.timezone_name = timezone_name
        self.action = action
        self.event_id = event_id
        today = datetime.now(ZoneInfo(timezone_name)).date()
        self.today = today
        self.year = year or today.year
        self.month = month or today.month
        self._build()

    def _build(self) -> None:
        self.clear_items()
        previous = discord.ui.Button(label="◀ Previous", style=discord.ButtonStyle.secondary, row=0)
        current = discord.ui.Button(
            label=f"{calendar.month_name[self.month]} {self.year}",
            style=discord.ButtonStyle.secondary, disabled=True, row=0,
        )
        following = discord.ui.Button(label="Next ▶", style=discord.ButtonStyle.secondary, row=0)
        previous.disabled = (self.year, self.month) <= (self.today.year, self.today.month)
        previous.callback = self._previous
        following.callback = self._next
        self.add_item(previous)
        self.add_item(current)
        self.add_item(following)

        last_day = calendar.monthrange(self.year, self.month)[1]
        available = [
            date(self.year, self.month, day)
            for day in range(1, last_day + 1)
            if date(self.year, self.month, day) >= self.today
        ]
        for group_index, days in enumerate((
            [item for item in available if item.day <= 15],
            [item for item in available if 16 <= item.day <= 30],
            [item for item in available if item.day == 31],
        )):
            if not days:
                continue
            options = [
                discord.SelectOption(
                    label=f"{item.day} · {item.strftime('%a')}",
                    value=item.isoformat(),
                    description=item.strftime("%B %d, %Y"),
                )
                for item in days
            ]
            selector = discord.ui.Select(
                placeholder=("Choose day 1-15" if group_index == 0 else "Choose day 16-30" if group_index == 1 else "Choose day 31"),
                min_values=1, max_values=1, options=options, row=group_index + 1,
            )
            selector.callback = self._selected
            self.add_item(selector)

    async def _previous(self, interaction: discord.Interaction) -> None:
        if self.month == 1:
            self.year -= 1
            self.month = 12
        else:
            self.month -= 1
        self._build()
        await interaction.response.edit_message(view=self)

    async def _next(self, interaction: discord.Interaction) -> None:
        if self.month == 12:
            self.year += 1
            self.month = 1
        else:
            self.month += 1
        self._build()
        await interaction.response.edit_message(view=self)

    async def _selected(self, interaction: discord.Interaction) -> None:
        selected_date = interaction.data["values"][0]
        if self.action == "proposal":
            await interaction.response.send_modal(ProposalModal(self.cog, selected_date))
        elif self.action == "schedule" and self.event_id is not None:
            await interaction.response.send_modal(ScheduleModal(self.cog, self.event_id, selected_date))
        elif self.action == "reschedule" and self.event_id is not None:
            await interaction.response.send_modal(EventRescheduleModal(self.cog, self.event_id, selected_date))
        else:
            await interaction.response.send_message("That calendar action is no longer available.", ephemeral=True)
        self.stop()


class ProposalReviewView(discord.ui.View):
    def __init__(self, cog: EventCommands, event_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.event_id = event_id
        confirm = discord.ui.Button(
            label="Confirm Proposal", style=discord.ButtonStyle.success,
            custom_id=f"movie:confirm:{event_id}",
        )
        customize = discord.ui.Button(
            label="Change Date / Time", style=discord.ButtonStyle.primary,
            custom_id=f"movie:approve:{event_id}",
        )
        reject = discord.ui.Button(
            label="Reject", style=discord.ButtonStyle.danger,
            custom_id=f"movie:reject:{event_id}",
        )
        confirm.callback = self.confirm_callback
        customize.callback = self.approve_callback
        reject.callback = self.reject_callback
        self.add_item(confirm)
        self.add_item(customize)
        self.add_item(reject)

    async def confirm_callback(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can approve proposals.", ephemeral=True)
            return
        if interaction.guild_id is None:
            await interaction.response.send_message("Use this control inside the server.", ephemeral=True)
            return

        event = await self.cog.bot.database.fetch_one(
            "SELECT * FROM events WHERE id = ? AND guild_id = ? AND status = 'PENDING_APPROVAL'",
            (self.event_id, interaction.guild_id),
        )
        if event is None or not event["proposed_start_at_utc"] or not event["proposed_duration_minutes"]:
            await interaction.response.send_message(
                "This proposal is missing its suggested schedule. Use Change Date / Time instead.",
                ephemeral=True,
            )
            return

        settings = await self.cog._settings(interaction.guild_id)
        timezone_name = settings["timezone"] if settings else event["timezone"]
        proposed_utc = datetime.fromisoformat(event["proposed_start_at_utc"])
        if proposed_utc.tzinfo is None:
            proposed_utc = proposed_utc.replace(tzinfo=timezone.utc)
        proposed_local = proposed_utc.astimezone(ZoneInfo(timezone_name))
        date_value = proposed_local.strftime("%Y-%m-%d")
        time_value = proposed_local.strftime("%H:%M")
        duration = int(event["proposed_duration_minutes"])

        await interaction.response.send_message(
            f"Confirming the submitted schedule for **{event['movie_title']}**:\n"
            f"**Date:** {date_value}\n**Time:** {time_value}\n"
            f"**Duration:** {duration} minutes\n\n"
            "Select the member who will host:",
            view=HostSelectionView(self.cog, self.event_id, date_value, time_value, duration),
            ephemeral=True,
        )

    async def approve_callback(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can approve proposals.", ephemeral=True)
            return
        settings = await self.cog._settings(interaction.guild_id or 0)
        timezone_name = settings["timezone"] if settings else "America/New_York"
        await interaction.response.send_message(
            "Choose the final date for this Movie Night:",
            view=CalendarDatePickerView(self.cog, timezone_name, action="schedule", event_id=self.event_id),
            ephemeral=True,
        )

    async def reject_callback(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can reject proposals.", ephemeral=True)
            return
        await interaction.response.send_modal(RejectModal(self.cog, self.event_id))


class ProposalClosedView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="Proposal closed", style=discord.ButtonStyle.secondary, disabled=True))


class ScheduleModal(discord.ui.Modal, title="Finalize Movie Night"):
    final_time = discord.ui.TextInput(label="Final start time (24-hour HH:MM)", placeholder="19:30", max_length=5)
    duration = discord.ui.TextInput(label="Duration in minutes (30-360)", placeholder="120", max_length=3)

    def __init__(self, cog: EventCommands, event_id: int, date_value: str) -> None:
        super().__init__()
        self.cog = cog
        self.event_id = event_id
        self.date_value = date_value

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not await self.cog._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can schedule proposals.", ephemeral=True)
            return
        try:
            duration = int(self.duration.value.strip())
            if not 30 <= duration <= 360:
                raise ValueError
            settings = await self.cog._settings(interaction.guild_id or 0)
            if settings is None:
                raise ValueError
            parse_local_start(self.date_value, self.final_time.value, settings["timezone"])
        except ValueError:
            await interaction.response.send_message(
                "Check the date, time, and duration. Choose a future date, use HH:MM, and enter 30-360 minutes.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Date selected: **{self.date_value}**. Select the member who will host this Movie Night:",
            view=HostSelectionView(self.cog, self.event_id, self.date_value, self.final_time.value, duration),
            ephemeral=True,
        )


class HostSelectionView(discord.ui.View):
    def __init__(self, cog: EventCommands, event_id: int, date_value: str, time_value: str, duration: int) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.event_id = event_id
        self.date_value = date_value
        self.time_value = time_value
        self.duration = duration
        selector = discord.ui.UserSelect(placeholder="Choose the assigned host", min_values=1, max_values=1)
        selector.callback = self.selected
        self.add_item(selector)

    async def selected(self, interaction: discord.Interaction) -> None:
        if not await self.cog._is_organizer(interaction):
            await interaction.response.send_message("Only Movie Night organizers can assign a host.", ephemeral=True)
            return
        selected = self.children[0].values[0]
        if not isinstance(selected, discord.Member):
            await interaction.response.send_message("Select a server member as the host.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await self.cog.schedule_event(
            interaction, self.event_id, selected, self.date_value, self.time_value, self.duration
        )
        self.stop()


class RejectModal(discord.ui.Modal, title="Reject Movie Suggestion"):
    reason = discord.ui.TextInput(
        label="Reason (optional)", placeholder="A short explanation for the submitter",
        required=False, style=discord.TextStyle.paragraph, max_length=500,
    )

    def __init__(self, cog: EventCommands, event_id: int) -> None:
        super().__init__()
        self.cog = cog
        self.event_id = event_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.reject_event(interaction, self.event_id, str(self.reason.value))


async def setup(bot: commands.Bot) -> None:
    cog = EventCommands(bot)
    await bot.add_cog(cog)
