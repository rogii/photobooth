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
UPDATE photos SET booth_id = events.booth_id FROM events
WHERE photos.event_id = events.id AND photos.booth_id IS NULL;
ALTER TABLE photos ALTER COLUMN booth_id SET NOT NULL;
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
ALTER TABLE events ADD COLUMN IF NOT EXISTS event_date date;
UPDATE events SET event_date = (created_at AT TIME ZONE 'UTC')::date WHERE event_date IS NULL;
ALTER TABLE events ALTER COLUMN event_date SET DEFAULT ((CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date);
ALTER TABLE events ALTER COLUMN event_date SET NOT NULL;
ALTER TABLE events ADD COLUMN IF NOT EXISTS uploads_closed_at timestamptz;

CREATE TABLE IF NOT EXISTS tv_displays (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    credential_hash bytea NOT NULL UNIQUE,
    event_id uuid REFERENCES events (id) ON DELETE SET NULL,
    slide_seconds integer NOT NULL DEFAULT 5 CHECK (slide_seconds BETWEEN 1 AND 120),
    config_revision integer NOT NULL DEFAULT 1,
    revoked_at timestamptz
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

ALTER TABLE photos ADD COLUMN IF NOT EXISTS purged_at timestamptz;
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

ALTER TABLE photos ADD COLUMN IF NOT EXISTS origin_event_id uuid;
ALTER TABLE photos ADD COLUMN IF NOT EXISTS origin_booth_session_id text;

UPDATE photos
SET origin_event_id = binding.event_id, origin_booth_session_id = binding.booth_session_id
FROM event_booths AS binding
WHERE photos.origin_event_id IS NULL AND photos.origin_booth_session_id IS NULL
    AND photos.event_id = binding.event_id AND photos.booth_id = binding.booth_id;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM photos WHERE origin_event_id IS NULL OR origin_booth_session_id IS NULL) THEN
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

ALTER TABLE photos ALTER COLUMN origin_event_id SET NOT NULL;
ALTER TABLE photos ALTER COLUMN origin_booth_session_id SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS photos_origin_upload_key
    ON photos (booth_id, origin_booth_session_id, upload_key);
DROP INDEX IF EXISTS photos_booth_upload_key;

CREATE OR REPLACE FUNCTION preserve_photo_origin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.booth_id, NEW.origin_booth_session_id, NEW.origin_event_id, NEW.upload_key)
        IS DISTINCT FROM
        (OLD.booth_id, OLD.origin_booth_session_id, OLD.origin_event_id, OLD.upload_key) THEN
        RAISE EXCEPTION 'Cannot change a capture origin' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER photos_preserve_origin
    BEFORE UPDATE OF booth_id, origin_booth_session_id, origin_event_id, upload_key ON photos
    FOR EACH ROW EXECUTE FUNCTION preserve_photo_origin();
