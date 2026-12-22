"""Portal-delegated owners, login attempts and server sessions.

Local credentials stay only as unbound history: no row can hold both a Portal
identity and local credentials, and a session can reference only a Portal-bound
owner. Local tokens, queues and limits leave the current schema.
"""

from alembic import op

revision = "0012_portal_sessions"
down_revision = "0011_password_recovery"
branch_labels = depends_on = None

SQL = r"""
ALTER TABLE users ALTER COLUMN email DROP NOT NULL;
ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL;
ALTER TABLE users DROP CONSTRAINT users_session_version_check;
ALTER TABLE users DROP COLUMN session_version;
ALTER TABLE users DROP COLUMN email_verification_required;
ALTER TABLE users ADD COLUMN portal_tenant_id text;
ALTER TABLE users ADD COLUMN portal_region text;
ALTER TABLE users ADD COLUMN portal_user_id uuid;
ALTER TABLE users ADD CONSTRAINT users_portal_identity_key
 UNIQUE (portal_tenant_id, portal_region, portal_user_id);
ALTER TABLE users ADD CONSTRAINT users_portal_binding_key
 UNIQUE (id, portal_tenant_id, portal_region, portal_user_id);
ALTER TABLE users ADD CONSTRAINT users_portal_identity_check CHECK (
 (portal_tenant_id IS NOT NULL AND portal_region IS NOT NULL AND portal_user_id IS NOT NULL
  AND length(portal_tenant_id) BETWEEN 1 AND 64 AND length(portal_region) BETWEEN 1 AND 64
  AND email IS NULL AND password_hash IS NULL
  AND email_verified_at IS NULL AND password_changed_at IS NULL)
 OR
 (portal_tenant_id IS NULL AND portal_region IS NULL AND portal_user_id IS NULL
  AND email IS NOT NULL AND password_hash IS NOT NULL)
);
DROP TABLE auth_tokens;
DROP TABLE email_confirmation_attempts;
DROP TABLE email_jobs;
DROP TABLE recovery_limits;
CREATE TABLE portal_login_attempts (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 browser_key_hash text NOT NULL CHECK (browser_key_hash ~ '^[0-9a-f]{64}$'),
 state_hash text NOT NULL UNIQUE CHECK (state_hash ~ '^[0-9a-f]{64}$'),
 code_challenge text NOT NULL CHECK (code_challenge ~ '^[A-Za-z0-9_-]{43}$'),
 code_verifier text NOT NULL CHECK (code_verifier ~ '^[A-Za-z0-9._~-]{43,128}$'),
 return_to text NOT NULL CHECK (
  (return_to = '/' OR (left(return_to, 1) = '/' AND left(return_to, 2) <> '//'))
  AND length(return_to) <= 512 AND return_to !~ '[[:cntrl:]\\]'
 ),
 created_at timestamptz NOT NULL DEFAULT now(),
 expires_at timestamptz NOT NULL CHECK (expires_at > created_at),
 consumed_at timestamptz,
 cancelled_at timestamptz,
 CHECK (NOT (consumed_at IS NOT NULL AND cancelled_at IS NOT NULL))
);
CREATE UNIQUE INDEX portal_login_attempts_pending_idx
 ON portal_login_attempts(browser_key_hash)
 WHERE consumed_at IS NULL AND cancelled_at IS NULL;
CREATE INDEX portal_login_attempts_cleanup_idx ON portal_login_attempts(expires_at);
CREATE TABLE portal_sessions (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 browser_key_hash text NOT NULL UNIQUE CHECK (browser_key_hash ~ '^[0-9a-f]{64}$'),
 session_hash text NOT NULL UNIQUE CHECK (session_hash ~ '^[0-9a-f]{64}$'),
 portal_token text NOT NULL CHECK (
  length(portal_token) BETWEEN 43 AND 512 AND portal_token ~ '^[A-Za-z0-9._~+/-]+=*$'
 ),
 user_id uuid NOT NULL,
 consumer_id text NOT NULL CHECK (length(consumer_id) BETWEEN 1 AND 64),
 tenant_id text NOT NULL CHECK (length(tenant_id) BETWEEN 1 AND 64),
 region text NOT NULL CHECK (length(region) BETWEEN 1 AND 64),
 portal_user_id uuid NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 expires_at timestamptz NOT NULL CHECK (expires_at > created_at),
 FOREIGN KEY (user_id, tenant_id, region, portal_user_id)
  REFERENCES users(id, portal_tenant_id, portal_region, portal_user_id) ON DELETE RESTRICT
);
CREATE INDEX portal_sessions_user_idx ON portal_sessions(user_id);
CREATE INDEX portal_sessions_cleanup_idx ON portal_sessions(expires_at);
CREATE TABLE portal_policy_revisions (
 consumer_id text NOT NULL CHECK (length(consumer_id) BETWEEN 1 AND 64),
 user_id uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
 max_revision bigint NOT NULL CHECK (max_revision >= 1),
 updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY (consumer_id, user_id)
);
"""


def upgrade():
    op.execute(SQL)


def downgrade():
    raise RuntimeError("Forward-only: retain Portal owners and server sessions")
