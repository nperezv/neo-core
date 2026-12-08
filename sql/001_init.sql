-- ==============================================================================
-- NEO v3 — Esquema base PostgreSQL (Paso 0)
-- Diseñado para trabajar con memoria viva por proyectos, agenda exacta,
-- despertador conversacional, cola nocturna (Quiet Hours) y borradores HITL.
-- ==============================================================================

CREATE SCHEMA IF NOT EXISTS neo_v3;
CREATE EXTENSION IF NOT EXISTS vector;

-- 1. Proyectos Vivos ("Index as: Mark II")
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

-- 2. Memoria Semántica y Episódica (preparada para pgvector + búsqueda Full-Text)
CREATE TABLE IF NOT EXISTS neo_v3.memories (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id BIGINT REFERENCES neo_v3.projects(id) ON DELETE SET NULL,
    kind TEXT NOT NULL CHECK (kind IN ('fact', 'preference', 'note', 'decision', 'incident')),
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 200),
    body TEXT NOT NULL CHECK (length(btrim(body)) BETWEEN 1 AND 20000),
    embedding VECTOR(1536),
    search_tsv TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('spanish', coalesce(title, '') || ' ' || coalesce(body, ''))
    ) STORED,
    source TEXT NOT NULL DEFAULT 'conversation',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS neo_memories_tsv_idx ON neo_v3.memories USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS neo_memories_project_idx ON neo_v3.memories (project_id);

-- 3. Agenda, Tareas y Recordatorios exactos
CREATE TABLE IF NOT EXISTS neo_v3.agenda (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id BIGINT REFERENCES neo_v3.projects(id) ON DELETE SET NULL,
    kind TEXT NOT NULL CHECK (kind IN ('tarea', 'evento', 'recordatorio')),
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 240),
    details TEXT NOT NULL DEFAULT '',
    due_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (status IN ('pendiente', 'completado', 'cancelado', 'notificado')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at TIMESTAMPTZ,
    CHECK (kind = 'tarea' OR due_at IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS neo_agenda_pending_idx
    ON neo_v3.agenda (due_at, id)
    WHERE status = 'pendiente';

-- 4. Despertador Conversacional y Briefing Matinal
CREATE TABLE IF NOT EXISTS neo_v3.wake_schedules (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    label TEXT NOT NULL DEFAULT 'Despertador principal',
    wake_time TIME NOT NULL,
    days_of_week SMALLINT[] NOT NULL DEFAULT '{1,2,3,4,5}', -- 1=Lunes ... 7=Domingo
    one_shot_date DATE,                                     -- Si no es nulo, alarma puntual
    enabled BOOLEAN NOT NULL DEFAULT true,
    actions JSONB NOT NULL DEFAULT '{
        "lights": {"enabled": true, "mode": "gradual", "target": "salon"},
        "music": {"enabled": false, "media_player": "", "source": ""},
        "morning_briefing": true,
        "include_night_events": true,
        "include_weather_advice": true
    }'::jsonb,
    last_triggered_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 5. Cola de Eventos y Silencio Nocturno (Event-Driven + Quiet Digest)
CREATE TABLE IF NOT EXISTS neo_v3.events_queue (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source TEXT NOT NULL,         -- 'home_assistant', 'watchdog', 'awx', 'mail', 'scheduler'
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

-- 6. Borradores con Aprobación Obligatoria (Human-in-the-Loop para correo/mensajes)
CREATE TABLE IF NOT EXISTS neo_v3.drafts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel TEXT NOT NULL CHECK (channel IN ('email', 'telegram', 'message')),
    recipient TEXT NOT NULL,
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

-- 7. Estado de Protocolos Activos e Historial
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

-- 8. Auditoría de Herramientas (sin censurar texto conversacional)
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
