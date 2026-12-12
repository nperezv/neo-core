-- ==============================================================================
-- NEO v3 — PostgreSQL Schema (Mark I)
-- Compatible with PostgreSQL 15/16+ with or without pgvector installed.
-- Isolated inside the neo_v3 schema so it never touches legacy neo_v2 tables.
-- ==============================================================================

CREATE SCHEMA IF NOT EXISTS neo_v3;

-- 1. Living Projects ("Index as: Mark II")
CREATE TABLE IF NOT EXISTS neo_v3.projects (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'archived')),
    repo_path TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS neo_v3.project_sessions (
    session_id TEXT PRIMARY KEY,
    project_slug TEXT REFERENCES neo_v3.projects(slug) ON DELETE SET NULL
);

-- 2. Episodic & Semantic Memory (Spanish full-text search + ready for pgvector)
CREATE TABLE IF NOT EXISTS neo_v3.memories (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id BIGINT REFERENCES neo_v3.projects(id) ON DELETE SET NULL,
    kind TEXT NOT NULL CHECK (kind IN ('fact', 'preference', 'note', 'decision', 'incident')),
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 200),
    body TEXT NOT NULL CHECK (length(btrim(body)) BETWEEN 1 AND 20000),
    search_tsv TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('spanish', coalesce(title, '') || ' ' || coalesce(body, ''))
    ) STORED,
    source TEXT NOT NULL DEFAULT 'conversation',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS neo_memories_tsv_idx ON neo_v3.memories USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS neo_memories_project_idx ON neo_v3.memories (project_id);

-- 3. Agenda, Tasks, and Exact Reminders
CREATE TABLE IF NOT EXISTS neo_v3.agenda (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id BIGINT REFERENCES neo_v3.projects(id) ON DELETE SET NULL,
    kind TEXT NOT NULL CHECK (kind IN ('task', 'event', 'reminder')),
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 240),
    details TEXT NOT NULL DEFAULT '',
    due_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'completed', 'cancelled', 'notified')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at TIMESTAMPTZ,
    CHECK (kind = 'task' OR due_at IS NOT NULL)
);

-- Existing reminders keep their original delivery behaviour until explicitly edited.
ALTER TABLE neo_v3.agenda ADD COLUMN IF NOT EXISTS actions JSONB NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS neo_agenda_pending_idx
    ON neo_v3.agenda (due_at, id)
    WHERE status = 'pending';

-- 4. Conversational Wake Schedules and Morning Briefing Routines
CREATE TABLE IF NOT EXISTS neo_v3.wake_schedules (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    label TEXT NOT NULL DEFAULT 'Primary Wake-up',
    wake_time TIME NOT NULL,
    days_of_week SMALLINT[] NOT NULL DEFAULT '{1,2,3,4,5}', -- 1=Monday ... 7=Sunday
    one_shot_date DATE,
    enabled BOOLEAN NOT NULL DEFAULT true,
    actions JSONB NOT NULL DEFAULT '{
        "lights": {"enabled": true, "mode": "gradual", "target": "living_room", "brightness_pct": 40},
        "music": {"enabled": false, "media_player": "", "source": ""},
        "morning_briefing": true,
        "include_night_events": true,
        "include_weather_advice": true
    }'::jsonb,
    last_triggered_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Explicit, reusable alarm options. Never copy a reminder title, date or journey.
CREATE TABLE IF NOT EXISTS neo_v3.alarm_preferences (
    session_id TEXT NOT NULL,
    project_slug TEXT NOT NULL,
    period TEXT NOT NULL CHECK (period IN ('weekday','weekend')),
    options JSONB NOT NULL,
    PRIMARY KEY (session_id, project_slug, period)
);

-- 5. Event Queue and Quiet Hours Night Digest
CREATE TABLE IF NOT EXISTS neo_v3.events_queue (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'high', 'critical')),
    title TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    delivery_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (delivery_status IN ('pending', 'queued_for_morning', 'delivered', 'dismissed')),
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS neo_events_delivery_idx
    ON neo_v3.events_queue (delivery_status, occurred_at);

-- 6. Human-in-the-Loop Drafts (Mandatory review before sending/executing)
CREATE TABLE IF NOT EXISTS neo_v3.drafts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel TEXT NOT NULL CHECK (channel IN ('email', 'telegram', 'message', 'playbook')),
    recipient TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_review'
        CHECK (status IN ('pending_review', 'approved', 'sent', 'cancelled', 'failed')),
    review_presented_at TIMESTAMPTZ,
    approved_at TIMESTAMPTZ,
    sent_at TIMESTAMPTZ,
    external_id TEXT,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 7. Unified Conversation History (Web HUD, Telegram, Voice)
CREATE TABLE IF NOT EXISTS neo_v3.chat_history (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'web',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS neo_chat_history_session_idx
    ON neo_v3.chat_history (session_id, id DESC);

-- A rolling conversation window, separate from project transcripts. No raw messages.
CREATE TABLE IF NOT EXISTS neo_v3.conversation_activity (
    channel TEXT NOT NULL,
    session_id TEXT NOT NULL,
    activity JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel, session_id)
);

-- 8. Active Protocol Runtime State
CREATE TABLE IF NOT EXISTS neo_v3.protocol_state (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    active_protocol TEXT NOT NULL DEFAULT 'standard',
    quiet_hours_override BOOLEAN,
    private_mode BOOLEAN NOT NULL DEFAULT false,
    active_project_slug TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO neo_v3.protocol_state (id, active_protocol)
VALUES (1, 'standard')
ON CONFLICT (id) DO NOTHING;

-- 9. Tool Execution and Token Usage Audit Log
CREATE TABLE IF NOT EXISTS neo_v3.tool_audit (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id TEXT NOT NULL,
    model_used TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    ok BOOLEAN NOT NULL,
    duration_ms INTEGER,
    summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
