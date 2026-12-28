"""Persist additional command keys for joined agreement operations."""

from alembic import op

revision = "0013_llm_command_aliases"
down_revision = "0012_portal_sessions"
branch_labels = depends_on = None

SQL = """
ALTER TABLE llm_operations ADD CONSTRAINT llm_operations_scope_id_key
 UNIQUE (owner_id, project_id, id);
CREATE TABLE llm_command_aliases (
 owner_id uuid NOT NULL,
 project_id uuid NOT NULL,
 command_key uuid NOT NULL,
 operation_id uuid NOT NULL,
 request_hash text NOT NULL,
 PRIMARY KEY (owner_id, project_id, command_key),
 FOREIGN KEY (owner_id, project_id, operation_id)
  REFERENCES llm_operations(owner_id, project_id, id) ON DELETE RESTRICT
);
"""


def upgrade():
    op.execute(SQL)


def downgrade():
    raise RuntimeError("LLM command aliases migration is forward-only")
