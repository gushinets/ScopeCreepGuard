"""Separate guest owners and opaque, expiring guest sessions."""

from alembic import op

revision = "0016_guest_sessions"
down_revision = "0015_portal_access"
branch_labels = depends_on = None

SQL = """
ALTER TABLE users ADD COLUMN is_guest boolean NOT NULL DEFAULT false;
ALTER TABLE users ADD CONSTRAINT users_guest_binding_key UNIQUE (id, is_guest);
ALTER TABLE users DROP CONSTRAINT users_portal_identity_check;
ALTER TABLE users ADD CONSTRAINT users_portal_identity_check CHECK (
 (NOT is_guest AND portal_tenant_id IS NOT NULL AND portal_region IS NOT NULL
  AND portal_user_id IS NOT NULL AND length(portal_tenant_id) BETWEEN 1 AND 64
  AND length(portal_region) BETWEEN 1 AND 64 AND email IS NULL AND password_hash IS NULL
  AND email_verified_at IS NULL AND password_changed_at IS NULL)
 OR
 (portal_tenant_id IS NULL AND portal_region IS NULL AND portal_user_id IS NULL AND (
  (NOT is_guest AND email IS NOT NULL AND password_hash IS NOT NULL)
  OR
  (is_guest AND email IS NULL AND password_hash IS NULL
   AND email_verified_at IS NULL AND password_changed_at IS NULL)
 ))
);
CREATE TABLE guest_sessions (
 session_hash text PRIMARY KEY CHECK (session_hash ~ '^[0-9a-f]{64}$'),
 user_id uuid NOT NULL UNIQUE,
 is_guest boolean NOT NULL DEFAULT true CHECK (is_guest),
 created_at timestamptz NOT NULL,
 expires_at timestamptz NOT NULL CHECK (expires_at > created_at),
 FOREIGN KEY (user_id, is_guest) REFERENCES users(id, is_guest) ON DELETE RESTRICT
);
CREATE INDEX guest_sessions_cleanup_idx ON guest_sessions(expires_at);
"""


def upgrade():
    op.execute(SQL)


def downgrade():
    raise RuntimeError("Forward-only: retain guest owners and workflow history")
