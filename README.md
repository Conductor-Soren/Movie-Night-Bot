
### Stage Channel requirements

- The Discord server must have Community enabled because Stage Channels are a Community feature.
- The bot needs permission to manage channels and create/manage Stage instances in the configured voice category. Its role must be high enough to manage the temporary channel.
- The bot creates a temporary Stage Channel 10 minutes before the event. It applies moderator permissions directly to the assigned host on that one channel only. It does not edit the host role, the Movie Organizer role, or `@everyone` server-wide permissions.
- Other members receive audience access on the temporary Stage Channel and can request to speak. The host receives channel-scoped Stage moderator permissions and speaker access.
- The Stage itself opens when the assigned host uses `/movie start event_id`, with the movie title as the Stage topic.

# Movie Night Bot

A Discord bot for proposing, approving, scheduling, and hosting community movie nights.

## Requirements

- Python 3.11 or newer
- A Discord application/bot invited to your server
- Bot permissions: View Channels, Send Messages, Embed Links, Read Message History, Manage Channels, Create Public Threads, Send Messages in Threads, and Connect/View Channel access as appropriate

## Install / update

Keep `.env` and `data/movie_night.db` when updating. Install dependencies in your virtual environment:

```bash
pip install -r requirements.txt
python bot.py
```

## Configuration

Copy `.env.example` to `.env` and set `DISCORD_TOKEN`. Set `GUILD_ID` during development for fast slash-command updates. Configure the organizer role, one combined public Movie Night channel, the private review channel, schedule channel, timezone, and optional `voice_category` using `/movie configure`. Members submit suggestions in the combined public channel; approved movie announcements are posted there too.

The configured timezone is used for proposal and event dates. The default is `America/New_York`. Dates are selected through an interactive calendar; users still enter the time as `HH:MM`.

For optional movie posters, set `TMDB_API_TOKEN` in `.env` to a TMDB API Read Access Token. Members can add an IMDb title URL when submitting. The bot uses the IMDb ID to look up the movie and poster through TMDB. A missing token, unavailable match, or API error does not block a submission. Do not share the token.

## Commands

- `/movie configure` - configure the organizer role, combined public Movie Night channel, review channel, schedule channel, timezone, and optional stage-channel category (server administrator)
- `/movie submit` - submit a movie proposal in the configured submissions channel
- `/movie upcoming` - show scheduled events
- `/movie start event_id` - assigned host marks their event as started
- `/movie end event_id` - assigned host marks their active event as completed
- `/movie cancel event_id reason` - organizer cancels a scheduled event

## Event workflow

1. Members submit a suggestion with `/movie submit` in the combined Movie Night channel.
2. Organizers approve it and assign the final date, time, duration, and host.
3. The bot publishes the announcement, creates its public discussion thread, and adds RSVP buttons.
4. Members can press the Going button to RSVP.
5. The bot sends reminders approximately 30 and 10 minutes before the start.
6. The bot creates a temporary Stage Channel 10 minutes before the event. If the bot was offline at that point, it creates the channel when it next sees the active event.
7. The assigned host uses `/movie start event_id`. The bot opens the Stage with the movie title as its topic, then pings only members who RSVP'd Going in the discussion thread. The host manually starts Discord Go Live/screen sharing.
8. The assigned host uses `/movie end event_id` when the event is over. The bot does not force-end the stream.
9. Once an active/completed event's temporary Stage Channel is empty, a 1-minute cleanup countdown begins. Rejoining resets the countdown.

The schedule channel displays currently active movies first, followed by upcoming scheduled movies. The bot edits the original announcement message when an event starts or ends. The event worker checks every 30 seconds and restores pending work from SQLite after restarts. RSVP controls are persistent across restarts.

## Cancellation

Organizers can use `/movie cancel event_id reason` for a scheduled event. The bot marks the event cancelled, updates its announcement, archives its discussion thread, removes it from the live schedule, and stops its scheduled reminders. It deletes the temporary Stage Channel immediately only if nobody is connected.

## Data

SQLite data is stored at `./data/movie_night.db` by default. Database migrations add Phase 3 columns and notification tracking automatically. Do not delete the database when updating the bot.


### Thread host controls

Each scheduled movie discussion thread contains persistent **Start**, **End**, and **Cancel** controls. Start and End are restricted to the assigned host. Cancel is restricted to configured organizers and asks for a reason. Controls are restored after bot restarts. Existing scheduled Phase 3 events receive a controls message in their discussion thread when the bot next starts.


### Proposal review buttons

Organizers can use **Confirm Proposal** to accept the submitter's proposed date, time, and duration without retyping them, then select the event host. Use **Change Date / Time** when the proposed schedule needs editing. **Reject** declines the suggestion.


## Phase 5.1: Event lifecycle reliability

This release hardens the existing event lifecycle without changing the normal Movie Night workflow.

- Starting an event verifies its temporary Stage Channel, opens a Stage instance with the movie title as its topic, then marks the event active and notifies Going RSVPs.
- The assigned host receives Stage moderator permissions only through a member-specific overwrite on that temporary Stage Channel. The server's roles and server-wide permissions are not modified. Other members join as audience and can request to speak.
- If the stored stage-channel ID points to a deleted channel, the bot clears the stale reference and can create a replacement.
- The original announcement is updated for cancellation as well as start and completion.
- Cancelling an event closes its discussion thread and cleans up its temporary Stage Channel. If members are still connected, cleanup waits until the channel has been empty for the configured one-minute grace period.
- Empty-channel cleanup and scheduled/active event processing isolate failures per event, so one broken event does not stop the rest of the worker cycle.
- Planned-end notices are retried if Discord cannot accept the message.
- On startup, the bot repairs active/completed/cancelled announcement statuses and refreshes the persistent schedule message.

The bot still does not automatically end a movie when its planned duration expires. It notifies the host, who chooses when to end the event.


### Phase 5.1.1: Single stage-channel announcement

Temporary stage-channel creation is now silent. The discussion thread receives its single stage-channel announcement when the assigned host starts the movie, together with the Going RSVP mentions. This avoids posting one message when the channel is created and a second message when the movie starts.


## Phase 5.2: Organizer management commands

The following organizer-only commands are available:

- `/movie info event_id`: privately displays event status, assigned host, schedule, duration, notes, discussion link, and RSVP counts/list.
- `/movie edit event_id`: optionally changes a scheduled event's title, notes, or assigned host. The original announcement, discussion thread title, and schedule message are refreshed.
- `/movie reschedule event_id`: opens the calendar selector, then asks for a new 24-hour local start time and duration. The original announcement and schedule are refreshed, and the 30/10-minute reminders are reset.
- `/movie remove event_id reason`: cancels a scheduled event using the existing cancellation and cleanup workflow.

These commands do not edit events that are already active, completed, or cancelled. The assigned host retains control of starting and ending an active movie.


## Phase 5.3: Expanded per-event control panel

The persistent control message in each Movie Night discussion thread now includes six buttons:

**Lifecycle row**
- Start: assigned host only; opens/verifies the Stage Channel, marks the event active, updates the announcement, and pings Going RSVPs.
- End: assigned host only; ends the event and updates the original announcement.
- Cancel: organizer only; opens the cancellation-reason modal.

**Organizer row**
- Info: organizer-only private event details and RSVP list.
- Edit: organizer-only modal to change title, notes, or assigned host. Enter a Discord user ID or mention for the host; use `NONE` to unassign. Enter `CLEAR` in notes to remove existing notes.
- Reschedule: organizer-only modal for date (`YYYY-MM-DD`), 24-hour time (`HH:MM`), and duration (30-360 minutes).

The extra controls are persistent and are restored on bot startup along with the existing Start/End/Cancel controls. Editing and rescheduling are limited to scheduled events. The original slash commands remain available.


## Phase 5.4: Submission and scheduled-movie role notifications

The `/movie configure` command now accepts two optional Discord roles:

- `submission_ping_role`: pinged in the organizer review channel whenever a member submits a movie.
- `scheduled_ping_role`: pinged in the public Movie Night announcement when a proposal is approved and officially scheduled. Members can opt into this role themselves using Discord's role controls.

Only the selected role is allowed to be mentioned by the bot; the notification does not use `@everyone` or ping individual users. If either option is omitted during reconfiguration, its existing role setting is preserved.

The member submission command is now `/movie submit`. The old `/movie suggest` command has been renamed and is no longer registered.


## Phase 5.6: Calendar dates and IMDb posters

- `/movie submit` opens a month-navigation calendar. Members choose a date, then enter the movie title, optional IMDb link, preferred time, duration, and notes.
- Organizer approval with **Change Date / Time**, the **Reschedule** control, and `/movie reschedule` use the same calendar selector.
- Day choices are split into dropdowns to fit Discord's component limits. Past dates are not offered.
- Optional IMDb URLs are validated and resolved through TMDB using the IMDb external ID. The poster and verified TMDB metadata are stored with the event.
- Posters and IMDb links appear in the organizer review embed and public scheduled announcement. A lookup failure does not prevent the proposal.
- TMDB attribution: The bot displays the required notice: “This product uses the TMDB API but is not endorsed or certified by TMDB.” TMDB also requires its approved logo in an About/Credits section. Before enabling poster lookup, add an approved logo from [TMDB's official logos and attribution page](https://www.themoviedb.org/about/logos-attribution) to the bot's credits/about information. Do not modify the logo.


## TMDB credits

Movie Night uses The Movie Database (TMDB) for movie metadata and poster images. This product uses the TMDB API but is not endorsed or certified by TMDB. Use an approved TMDB logo in the bot's About/Credits information as described at https://www.themoviedb.org/about/logos-attribution.
