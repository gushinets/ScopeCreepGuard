"""Persist Portal access floors and the last observed snapshot identity."""

from alembic import op

revision = "0015_portal_access"
down_revision = "0014_llm_command_keys"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE public.portal_access_revisions (
            consumer_id text NOT NULL,
            tenant_id text NOT NULL,
            region text NOT NULL,
            portal_user_id uuid NOT NULL,
            max_access_revision bigint NOT NULL,
            observed_policy_revision bigint,
            observed_access_revision bigint,
            evidence text,
            PRIMARY KEY (consumer_id, tenant_id, region, portal_user_id),
            CONSTRAINT portal_access_revision_bounds CHECK (
                max_access_revision >= 0 AND (
                    (observed_policy_revision IS NULL AND observed_access_revision IS NULL
                     AND evidence IS NULL)
                    OR (observed_policy_revision IS NOT NULL
                        AND observed_access_revision IS NOT NULL
                        AND evidence IS NOT NULL
                        AND observed_policy_revision BETWEEN 1 AND 9007199254740991
                        AND observed_access_revision BETWEEN 0 AND max_access_revision
                        AND evidence ~ '^[0-9a-f]{64}$')
                )
            )
        )
    """)


def downgrade():
    raise RuntimeError("Portal access revision floors cannot be discarded")
