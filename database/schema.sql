CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    movie_title TEXT NOT NULL,
    submitter_id INTEGER NOT NULL,
    approved_by INTEGER,
    assigned_host_id INTEGER,
    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL'
        CHECK (status IN ('PENDING_APPROVAL', 'SCHEDULED', 'ACTIVE', 'COMPLETED', 'REJECTED', 'CANCELLED', 'MISSED')),
    proposed_start_at_utc TEXT,
    start_at_utc TEXT,
    timezone TEXT NOT NULL,
    duration_minutes INTEGER NOT NULL CHECK (duration_minutes BETWEEN 30 AND 360),
    proposed_duration_minutes INTEGER,
    notes TEXT,
    imdb_id TEXT,
    imdb_url TEXT,
    tmdb_id INTEGER,
    poster_path TEXT,
    metadata_title TEXT,
    rejection_reason TEXT,
    scheduled_end_at_utc TEXT,
    actual_start_at_utc TEXT,
    actual_end_at_utc TEXT,
    voice_channel_id INTEGER,
    proposal_message_id INTEGER,
    announcement_message_id INTEGER,
    announcement_channel_id INTEGER,
    discussion_thread_id INTEGER,
    thread_control_message_id INTEGER,
    planned_end_notified_at_utc TEXT,
    empty_since_utc TEXT,
    voice_channel_created_at_utc TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_guild_status_start
    ON events(guild_id, status, start_at_utc);

CREATE TABLE IF NOT EXISTS rsvps (
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    response TEXT NOT NULL CHECK (response IN ('GOING', 'NOT_GOING')),
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (event_id, user_id)
);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    organizer_role_id INTEGER,
    suggestions_channel_id INTEGER,
    review_channel_id INTEGER,
    announcements_channel_id INTEGER,
    schedule_channel_id INTEGER,
    schedule_message_id INTEGER,
    log_channel_id INTEGER,
    voice_category_id INTEGER,
    submission_ping_role_id INTEGER,
    scheduled_ping_role_id INTEGER,
    timezone TEXT NOT NULL DEFAULT 'America/New_York',
    reminder_settings TEXT NOT NULL DEFAULT '[30,10]',
    cleanup_grace_minutes INTEGER NOT NULL DEFAULT 1
        CHECK (cleanup_grace_minutes BETWEEN 1 AND 120)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER REFERENCES events(id) ON DELETE SET NULL,
    actor_id INTEGER,
    action TEXT NOT NULL,
    details TEXT,
    created_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_log_event_created
    ON audit_log(event_id, created_at_utc);


CREATE TABLE IF NOT EXISTS event_notifications (
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    notification_key TEXT NOT NULL,
    sent_at_utc TEXT NOT NULL,
    PRIMARY KEY (event_id, notification_key)
);
