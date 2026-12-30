"""Share guest entry and operation limits across API instances."""

from alembic import op

revision = "0017_guest_limits"
down_revision = "0016_guest_sessions"
branch_labels = depends_on = None

SQL = """
CREATE TABLE guest_limits (
    bucket text PRIMARY KEY,
    resets_at timestamptz NOT NULL,
    used bigint NOT NULL CHECK (used > 0)
);
CREATE INDEX guest_limits_cleanup_idx ON guest_limits(resets_at);
"""


def upgrade():
    op.execute(SQL)


def downgrade():
    raise RuntimeError("Forward-only: retain shared guest limits")
