-- Copyright (C) 2026 Jonas Brehmer

CREATE TABLE IF NOT EXISTS booths (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    token_hash bytea NOT NULL UNIQUE,
    revoked_at timestamptz
);

CREATE TABLE IF NOT EXISTS events (
    id uuid PRIMARY KEY,
    booth_id uuid NOT NULL REFERENCES booths (id),
    booth_session_id text NOT NULL,
    name text NOT NULL,
    guest_password_hash text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (booth_id, booth_session_id)
);

CREATE TABLE IF NOT EXISTS photos (
    id uuid PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES events (id),
    upload_key uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, upload_key)
);

CREATE INDEX IF NOT EXISTS photos_event_order
    ON photos (event_id, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS login_attempts (
    bucket text PRIMARY KEY,
    attempts integer NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS login_attempts_expiry ON login_attempts (expires_at);

CREATE TABLE IF NOT EXISTS gallery_accounts (
    id uuid PRIMARY KEY,
    username text NOT NULL CHECK (username COLLATE "C" ~ '^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$'),
    username_key text GENERATED ALWAYS AS (lower(username COLLATE "C")) STORED UNIQUE,
    password_hash text NOT NULL,
    role text NOT NULL CHECK (role IN ('owner', 'admin', 'coordinator', 'user'))
);

CREATE UNIQUE INDEX IF NOT EXISTS gallery_single_owner ON gallery_accounts (role) WHERE role = 'owner';
ALTER TABLE gallery_accounts ALTER COLUMN password_hash DROP NOT NULL;
ALTER TABLE gallery_accounts ADD COLUMN IF NOT EXISTS enabled boolean NOT NULL DEFAULT true;

CREATE TABLE IF NOT EXISTS gallery_account_sessions (
    token_hash bytea PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES gallery_accounts (id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS gallery_account_sessions_expiry ON gallery_account_sessions (expires_at);
CREATE INDEX IF NOT EXISTS gallery_account_sessions_account ON gallery_account_sessions (account_id);

CREATE TABLE IF NOT EXISTS gallery_account_events (
    account_id uuid NOT NULL REFERENCES gallery_accounts (id) ON DELETE CASCADE,
    event_id uuid NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    PRIMARY KEY (account_id, event_id)
);

CREATE TABLE IF NOT EXISTS gallery_account_links (
    token_hash bytea PRIMARY KEY,
    account_id uuid NOT NULL UNIQUE REFERENCES gallery_accounts (id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS gallery_account_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_id uuid NOT NULL REFERENCES gallery_accounts (id),
    resource_id uuid NOT NULL,
    action text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE gallery_account_audit ADD COLUMN IF NOT EXISTS detail text;

CREATE TABLE IF NOT EXISTS backup_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    destination text,
    daily boolean NOT NULL DEFAULT false,
    requested_at timestamptz,
    last_started_at timestamptz,
    last_finished_at timestamptz,
    last_success_at timestamptz,
    last_result text
);

INSERT INTO backup_settings DEFAULT VALUES ON CONFLICT DO NOTHING;

ALTER TABLE events ALTER COLUMN booth_id DROP NOT NULL;
ALTER TABLE events ALTER COLUMN booth_session_id DROP NOT NULL;

CREATE TABLE IF NOT EXISTS event_booths (
    event_id uuid NOT NULL REFERENCES events (id),
    booth_id uuid NOT NULL REFERENCES booths (id),
    booth_session_id text NOT NULL,
    PRIMARY KEY (booth_id, booth_session_id),
    UNIQUE (event_id, booth_id)
);

INSERT INTO event_booths (event_id, booth_id, booth_session_id)
SELECT id, booth_id, booth_session_id FROM events
WHERE booth_id IS NOT NULL AND booth_session_id IS NOT NULL
ON CONFLICT DO NOTHING;

ALTER TABLE photos ADD COLUMN IF NOT EXISTS booth_id uuid REFERENCES booths (id);
ALTER TABLE photos ADD COLUMN IF NOT EXISTS source_type text NOT NULL DEFAULT 'booth';
UPDATE photos SET booth_id = events.booth_id FROM events
WHERE photos.event_id = events.id AND photos.booth_id IS NULL AND photos.source_type = 'booth';
ALTER TABLE photos ALTER COLUMN booth_id DROP NOT NULL;
ALTER TABLE photos DROP CONSTRAINT IF EXISTS photos_event_id_upload_key_key;

CREATE TABLE IF NOT EXISTS event_assets (
    event_id uuid NOT NULL REFERENCES events (id),
    kind text NOT NULL CHECK (kind IN ('overlay', 'logo')),
    revision text NOT NULL,
    png bytea NOT NULL,
    PRIMARY KEY (event_id, kind)
);

DO $$
BEGIN
    IF to_regclass('logo_library') IS NULL THEN
        CREATE TABLE logo_library (
            id text PRIMARY KEY,
            revision text NOT NULL,
            png bytea
        );
        INSERT INTO logo_library (id, revision, png)
        SELECT DISTINCT ON (revision) revision || '--Event logo.png', revision, png
        FROM event_assets
        WHERE kind = 'logo'
        ORDER BY revision, event_id;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS booth_admin_status (
    booth_id uuid PRIMARY KEY REFERENCES booths (id) ON DELETE CASCADE,
    last_seen timestamptz NOT NULL,
    snapshot jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS booth_admin_commands (
    booth_id uuid PRIMARY KEY REFERENCES booths (id) ON DELETE CASCADE,
    id uuid NOT NULL UNIQUE,
    action text NOT NULL,
    payload bytea,
    state text NOT NULL CHECK (state IN ('queued', 'delivered', 'applied', 'failed', 'expired')),
    result jsonb,
    expires_at timestamptz NOT NULL
);

ALTER TABLE photos ADD COLUMN IF NOT EXISTS source_filename text;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS booth_deleted boolean NOT NULL DEFAULT false;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS delete_ack_at timestamptz;

CREATE INDEX IF NOT EXISTS photos_pending_delete ON photos (booth_id, deleted_at)
    WHERE deleted_at IS NOT NULL AND delete_ack_at IS NULL;

ALTER TABLE events ADD COLUMN IF NOT EXISTS slideshow_seconds integer NOT NULL DEFAULT 5
    CHECK (slideshow_seconds BETWEEN 1 AND 120);
ALTER TABLE events ADD COLUMN IF NOT EXISTS is_public boolean NOT NULL DEFAULT false;
ALTER TABLE events ADD COLUMN IF NOT EXISTS is_link_shared boolean NOT NULL DEFAULT false;
ALTER TABLE events ADD COLUMN IF NOT EXISTS guest_share_id uuid;
ALTER TABLE events ADD COLUMN IF NOT EXISTS event_date date;
UPDATE events SET event_date = (created_at AT TIME ZONE 'UTC')::date WHERE event_date IS NULL;
ALTER TABLE events ALTER COLUMN event_date SET DEFAULT ((CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date);
ALTER TABLE events ALTER COLUMN event_date SET NOT NULL;
ALTER TABLE events ADD COLUMN IF NOT EXISTS uploads_closed_at timestamptz;
ALTER TABLE events ADD COLUMN IF NOT EXISTS upload_closure_reason text;
ALTER TABLE events ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE events ADD COLUMN IF NOT EXISTS purge_booth_sessions boolean NOT NULL DEFAULT false;
ALTER TABLE event_booths ADD COLUMN IF NOT EXISTS session_purge_ack_at timestamptz;
ALTER TABLE events ADD COLUMN IF NOT EXISTS is_historical boolean NOT NULL DEFAULT false
    CHECK (NOT is_historical OR uploads_closed_at IS NOT NULL);

CREATE TABLE IF NOT EXISTS historical_sessions (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    event_date date NOT NULL,
    ratio text NOT NULL CHECK (ratio IN ('original', '16:9', '3:2', '4:3', '1:1', '9:16')),
    visibility text NOT NULL CHECK (visibility IN ('private', 'link', 'public')),
    overlay bytea,
    logo bytea
);

CREATE TABLE IF NOT EXISTS historical_import_batches (
    id uuid PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES historical_sessions (id),
    created_by uuid NOT NULL REFERENCES gallery_accounts (id),
    archive_name text NOT NULL,
    inbox_stat jsonb,
    include_purged boolean NOT NULL DEFAULT false,
    state text NOT NULL DEFAULT 'draft' CHECK (state IN ('draft', 'queued', 'running', 'complete', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    processed integer NOT NULL DEFAULT 0,
    total integer NOT NULL DEFAULT 0,
    added integer NOT NULL DEFAULT 0,
    duplicates integer NOT NULL DEFAULT 0,
    error text,
    UNIQUE (id, event_id)
);

CREATE INDEX IF NOT EXISTS historical_import_pending ON historical_import_batches (created_at, id)
    WHERE state IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS recovery_manifests (
    booth_id uuid PRIMARY KEY REFERENCES booths (id) ON DELETE CASCADE,
    captures jsonb NOT NULL,
    reported_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS recovery_operations (
    id uuid PRIMARY KEY,
    booth_id uuid NOT NULL,
    booth_session_id text NOT NULL,
    source_event_id uuid NOT NULL REFERENCES events (id),
    destination_event_id uuid NOT NULL REFERENCES events (id),
    actor_id uuid REFERENCES gallery_accounts (id),
    surface text NOT NULL CHECK (surface IN ('gallery', 'local', 'remote')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (booth_id, booth_session_id) REFERENCES event_booths (booth_id, booth_session_id)
);

CREATE INDEX IF NOT EXISTS recovery_operations_event ON recovery_operations (source_event_id, created_at DESC);

CREATE TABLE IF NOT EXISTS recovery_routes (
    booth_id uuid NOT NULL,
    booth_session_id text NOT NULL,
    upload_key uuid NOT NULL,
    operation_id uuid NOT NULL REFERENCES recovery_operations (id),
    completed_at timestamptz,
    failed_at timestamptz,
    PRIMARY KEY (booth_id, booth_session_id, upload_key),
    FOREIGN KEY (booth_id, booth_session_id) REFERENCES event_booths (booth_id, booth_session_id)
);

CREATE TABLE IF NOT EXISTS tv_displays (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    credential_hash bytea NOT NULL UNIQUE,
    slide_seconds integer NOT NULL DEFAULT 5 CHECK (slide_seconds BETWEEN 1 AND 120),
    config_revision integer NOT NULL DEFAULT 1,
    revoked_at timestamptz
);

ALTER TABLE tv_displays ADD COLUMN IF NOT EXISTS cycle_hours numeric NOT NULL DEFAULT 12
    CHECK (cycle_hours BETWEEN 0.01 AND 8760);
ALTER TABLE tv_displays ADD COLUMN IF NOT EXISTS favor_recent boolean NOT NULL DEFAULT true;
ALTER TABLE tv_displays ADD COLUMN IF NOT EXISTS rotation_degrees integer NOT NULL DEFAULT 0
    CHECK (rotation_degrees IN (0, 90, 180, 270));
ALTER TABLE tv_displays ADD COLUMN IF NOT EXISTS layout text NOT NULL DEFAULT 'single'
    CHECK (layout IN ('single', 'grid4', 'grid9'));
ALTER TABLE tv_displays ADD COLUMN IF NOT EXISTS max_grid_photos integer
    CHECK (max_grid_photos BETWEEN 1 AND 16);
ALTER TABLE tv_displays ADD COLUMN IF NOT EXISTS event_qr_corner text NOT NULL DEFAULT 'off'
    CHECK (event_qr_corner IN ('off', 'top-left', 'top-right', 'bottom-left', 'bottom-right'));
ALTER TABLE tv_displays ADD COLUMN IF NOT EXISTS slideshow_schedule jsonb;

CREATE TABLE IF NOT EXISTS tv_assignments (
    display_id uuid NOT NULL REFERENCES tv_displays (id) ON DELETE CASCADE,
    event_id uuid NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    weight numeric NOT NULL DEFAULT 1 CHECK (weight BETWEEN 0.01 AND 1000),
    is_live boolean NOT NULL DEFAULT false,
    PRIMARY KEY (display_id, event_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS tv_one_live_assignment ON tv_assignments (display_id) WHERE is_live;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = 'tv_displays'::regclass
            AND attname = 'event_id' AND NOT attisdropped
    ) THEN
        INSERT INTO tv_assignments (display_id, event_id)
        SELECT id, event_id FROM tv_displays WHERE event_id IS NOT NULL ON CONFLICT DO NOTHING;
        ALTER TABLE tv_displays DROP COLUMN event_id;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS tv_rotation (
    display_id uuid PRIMARY KEY REFERENCES tv_displays (id) ON DELETE CASCADE,
    cycle_started_at timestamptz,
    last_regular_id uuid,
    offer_photo_id uuid,
    offer_token uuid,
    offer_favorite boolean,
    live_event_id uuid,
    live_cursor bigint NOT NULL DEFAULT 0,
    live_photo_id uuid,
    live_acknowledged boolean NOT NULL DEFAULT false,
    live_burst integer NOT NULL DEFAULT 0,
    regular_break boolean NOT NULL DEFAULT false,
    revision integer
);

CREATE TABLE IF NOT EXISTS tv_rotation_seen (
    display_id uuid NOT NULL REFERENCES tv_displays (id) ON DELETE CASCADE,
    photo_id uuid NOT NULL REFERENCES photos (id) ON DELETE CASCADE,
    favorite boolean NOT NULL,
    PRIMARY KEY (display_id, photo_id, favorite)
);

ALTER TABLE tv_rotation ADD COLUMN IF NOT EXISTS buffer_seed uuid;
ALTER TABLE tv_rotation ADD COLUMN IF NOT EXISTS buffer_photo_id uuid;
ALTER TABLE tv_rotation ADD COLUMN IF NOT EXISTS live_pass_last_id uuid;
ALTER TABLE tv_rotation ADD COLUMN IF NOT EXISTS offer_grid_ids uuid[] NOT NULL DEFAULT '{}';
ALTER TABLE tv_rotation ADD COLUMN IF NOT EXISTS last_grid_ids uuid[] NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS tv_rotation_live_pass (
    display_id uuid NOT NULL REFERENCES tv_displays (id) ON DELETE CASCADE,
    photo_id uuid NOT NULL REFERENCES photos (id) ON DELETE CASCADE,
    was_live boolean NOT NULL,
    PRIMARY KEY (display_id, photo_id)
);

CREATE TABLE IF NOT EXISTS tv_pairings (
    id uuid PRIMARY KEY,
    code text NOT NULL UNIQUE,
    registration_hash bytea NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    approved_name text,
    approved_event_id uuid REFERENCES events (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS tv_pairings_expiry ON tv_pairings (expires_at);

CREATE TABLE IF NOT EXISTS tv_display_status (
    display_id uuid PRIMARY KEY REFERENCES tv_displays (id) ON DELETE CASCADE,
    last_seen timestamptz NOT NULL,
    current_photo_id uuid REFERENCES photos (id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS tv_device_reports (
    display_id uuid PRIMARY KEY REFERENCES tv_displays (id) ON DELETE CASCADE,
    credential_hash bytea UNIQUE,
    last_seen timestamptz,
    snapshot jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS tv_power_requests (
    display_id uuid PRIMARY KEY REFERENCES tv_displays (id) ON DELETE CASCADE,
    id uuid NOT NULL UNIQUE,
    action text NOT NULL CHECK (action IN ('shutdown', 'restart')),
    credential_hash bytea NOT NULL,
    expires_at timestamptz NOT NULL,
    offered_at timestamptz,
    ready_at timestamptz,
    dispatched_at timestamptz,
    failed_at timestamptz
);

ALTER TABLE photos ADD COLUMN IF NOT EXISTS purged_at timestamptz;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS purge_on_booth boolean NOT NULL DEFAULT true;
CREATE INDEX IF NOT EXISTS photos_gallery_purge_pending ON photos (event_id, id) WHERE purged_at IS NULL;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS purge_sha256 text;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS purge_ack_at timestamptz;
CREATE INDEX IF NOT EXISTS photos_pending_purge ON photos (booth_id, purged_at)
    WHERE purged_at IS NOT NULL AND purge_ack_at IS NULL;

ALTER TABLE events ADD COLUMN IF NOT EXISTS slideshow_transition text NOT NULL DEFAULT 'instant'
    CHECK (slideshow_transition IN ('instant', 'fade', 'slide', 'zoom'));
ALTER TABLE events ADD COLUMN IF NOT EXISTS slideshow_live_seconds integer NOT NULL DEFAULT 10
    CHECK (slideshow_live_seconds BETWEEN 1 AND 120);

ALTER TABLE photos ADD COLUMN IF NOT EXISTS hidden_at timestamptz;

CREATE TABLE IF NOT EXISTS capture_feedback (
    photo_id uuid NOT NULL REFERENCES photos (id) ON DELETE CASCADE,
    session_hash bytea NOT NULL,
    kind text NOT NULL CHECK (kind IN ('upvote', 'report')),
    reviewed boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (photo_id, kind, session_hash)
);

CREATE INDEX IF NOT EXISTS capture_feedback_pending_reports ON capture_feedback (photo_id)
    WHERE kind = 'report' AND NOT reviewed;

ALTER TABLE capture_feedback ADD COLUMN IF NOT EXISTS reason varchar(500);
ALTER TABLE capture_feedback ADD COLUMN IF NOT EXISTS resolution text
    CHECK (resolution IN ('keep', 'hide', 'auto_hide'));

ALTER TABLE event_booths ADD COLUMN IF NOT EXISTS footer_logo_id text;

CREATE TABLE IF NOT EXISTS gallery_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    language text,
    report_hide_threshold integer CHECK (report_hide_threshold > 0)
);

INSERT INTO gallery_settings DEFAULT VALUES ON CONFLICT DO NOTHING;

ALTER TABLE photos ADD COLUMN IF NOT EXISTS captured_at timestamptz;

CREATE TABLE IF NOT EXISTS event_upload_heads (
    event_id uuid PRIMARY KEY REFERENCES events (id) ON DELETE CASCADE,
    position bigint NOT NULL
);

CREATE TABLE IF NOT EXISTS event_upload_feed (
    event_id uuid NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    position bigint NOT NULL,
    photo_id uuid NOT NULL UNIQUE REFERENCES photos (id) ON DELETE CASCADE,
    PRIMARY KEY (event_id, position)
);

ALTER TABLE photos ADD COLUMN IF NOT EXISTS origin_event_id uuid;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS origin_booth_session_id text;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS import_batch_id uuid;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS import_sha256 text;

UPDATE photos
SET origin_event_id = binding.event_id, origin_booth_session_id = binding.booth_session_id
FROM event_booths AS binding
WHERE photos.source_type = 'booth' AND photos.origin_event_id IS NULL AND photos.origin_booth_session_id IS NULL
    AND photos.event_id = binding.event_id AND photos.booth_id = binding.booth_id;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM photos WHERE source_type = 'booth'
               AND (origin_event_id IS NULL OR origin_booth_session_id IS NULL OR booth_id IS NULL)) THEN
        RAISE EXCEPTION 'Cannot migrate capture origins: one or more photos lack an original booth session binding';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'photos'::regclass
            AND conname = 'photos_origin_binding_fk'
    ) THEN
        CREATE UNIQUE INDEX IF NOT EXISTS event_booths_origin_binding
            ON event_booths (booth_id, booth_session_id, event_id);
        ALTER TABLE photos ADD CONSTRAINT photos_origin_binding_fk
            FOREIGN KEY (booth_id, origin_booth_session_id, origin_event_id)
            REFERENCES event_booths (booth_id, booth_session_id, event_id);
    END IF;
END
$$;

ALTER TABLE photos ALTER COLUMN origin_event_id DROP NOT NULL;
ALTER TABLE photos ALTER COLUMN origin_booth_session_id DROP NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'photos'::regclass
                   AND conname = 'photos_source_integrity') THEN
        ALTER TABLE photos ADD CONSTRAINT photos_source_integrity CHECK (
            (source_type = 'booth' AND booth_id IS NOT NULL AND origin_event_id IS NOT NULL
                AND origin_booth_session_id IS NOT NULL AND import_batch_id IS NULL AND import_sha256 IS NULL)
            OR (source_type = 'historical_import' AND booth_id IS NULL AND origin_event_id IS NULL
                AND origin_booth_session_id IS NULL AND import_batch_id IS NOT NULL
                AND import_sha256 IS NOT NULL AND import_sha256 ~ '^[0-9a-f]{64}$')
        );
        ALTER TABLE photos ADD CONSTRAINT photos_import_batch_event
            FOREIGN KEY (import_batch_id, event_id) REFERENCES historical_import_batches (id, event_id);
    END IF;
END
$$;
CREATE UNIQUE INDEX IF NOT EXISTS photos_import_active_digest ON photos (event_id, import_sha256)
    WHERE source_type = 'historical_import' AND purged_at IS NULL;
CREATE INDEX IF NOT EXISTS photos_import_digest ON photos (event_id, import_sha256)
    WHERE source_type = 'historical_import';
CREATE UNIQUE INDEX IF NOT EXISTS photos_origin_upload_key
    ON photos (booth_id, origin_booth_session_id, upload_key);
DROP INDEX IF EXISTS photos_booth_upload_key;

CREATE OR REPLACE FUNCTION preserve_photo_origin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.booth_id, NEW.origin_booth_session_id, NEW.origin_event_id, NEW.upload_key,
        NEW.source_type, NEW.import_batch_id, NEW.import_sha256)
        IS DISTINCT FROM
        (OLD.booth_id, OLD.origin_booth_session_id, OLD.origin_event_id, OLD.upload_key,
        OLD.source_type, OLD.import_batch_id, OLD.import_sha256) THEN
        RAISE EXCEPTION 'Cannot change a capture origin' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER photos_preserve_origin
    BEFORE UPDATE OF booth_id, origin_booth_session_id, origin_event_id, upload_key, source_type,
        import_batch_id, import_sha256 ON photos
    FOR EACH ROW EXECUTE FUNCTION preserve_photo_origin();
ALTER TABLE event_assets ADD COLUMN IF NOT EXISTS reapply_existing boolean NOT NULL DEFAULT false;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS applied_overlay_revision text;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS overlay_retry_at timestamptz;

CREATE TABLE IF NOT EXISTS device_releases (
    kind text NOT NULL CHECK (kind IN ('tv', 'booth')),
    version integer NOT NULL CHECK (version > 0),
    revision text NOT NULL,
    bundle bytea NOT NULL,
    signature bytea NOT NULL,
    PRIMARY KEY (kind, version)
);

-- Set the default separately so earlier releases retain an unknown addition time.
ALTER TABLE device_releases ADD COLUMN IF NOT EXISTS added_at timestamptz;
ALTER TABLE device_releases ALTER COLUMN added_at SET DEFAULT now();
ALTER TABLE device_releases ADD COLUMN IF NOT EXISTS released_at timestamptz;
ALTER TABLE device_releases ADD COLUMN IF NOT EXISTS release_url text;
ALTER TABLE device_releases ADD COLUMN IF NOT EXISTS semver text;
CREATE UNIQUE INDEX IF NOT EXISTS device_release_semver ON device_releases (kind, semver) WHERE semver IS NOT NULL;
ALTER TABLE device_releases ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE device_releases ALTER COLUMN bundle DROP NOT NULL;
ALTER TABLE device_releases ALTER COLUMN signature DROP NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'device_releases'::regclass
            AND conname = 'device_releases_archive_integrity'
    ) THEN
        ALTER TABLE device_releases ADD CONSTRAINT device_releases_archive_integrity CHECK (
            (deleted_at IS NULL AND bundle IS NOT NULL AND signature IS NOT NULL)
            OR (deleted_at IS NOT NULL AND bundle IS NULL AND signature IS NULL)
        );
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS device_update_agents (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL CHECK (kind IN ('tv', 'booth')),
    booth_id uuid REFERENCES booths ON DELETE CASCADE,
    tv_id uuid REFERENCES tv_displays ON DELETE CASCADE,
    token_hash text NOT NULL UNIQUE,
    revoked_at timestamptz,
    last_seen timestamptz,
    installed_version integer NOT NULL DEFAULT 0,
    highest_version integer NOT NULL DEFAULT 0,
    CHECK ((kind = 'booth' AND booth_id IS NOT NULL AND tv_id IS NULL)
        OR (kind = 'tv' AND tv_id IS NOT NULL AND booth_id IS NULL))
);
ALTER TABLE device_update_agents ALTER COLUMN token_hash DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS device_update_active_booth ON device_update_agents (booth_id) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS device_update_active_tv ON device_update_agents (tv_id) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS device_update_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id uuid NOT NULL REFERENCES device_update_agents ON DELETE CASCADE,
    kind text NOT NULL,
    version integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'delivered', 'installed', 'rolled_back', 'failed')),
    detail text,
    FOREIGN KEY (kind, version) REFERENCES device_releases (kind, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS device_update_one_open_job ON device_update_jobs (agent_id)
    WHERE state IN ('queued', 'delivered');
