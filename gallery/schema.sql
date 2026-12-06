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
CREATE UNIQUE INDEX IF NOT EXISTS photos_booth_upload_key ON photos (event_id, booth_id, upload_key);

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
