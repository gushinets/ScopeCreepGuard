"""Reserve primary and joined command keys in one project-scoped namespace."""

from alembic import op

revision = "0014_llm_command_keys"
down_revision = "0013_llm_command_aliases"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    LOCK TABLE llm_operations, llm_command_aliases IN SHARE ROW EXCLUSIVE MODE;
    CREATE TABLE llm_command_keys (
      owner_id uuid NOT NULL,
      project_id uuid NOT NULL,
      command_key uuid NOT NULL,
      PRIMARY KEY (owner_id, project_id, command_key)
    );
    INSERT INTO llm_command_keys
      SELECT owner_id, project_id, command_key FROM llm_operations
      UNION ALL
      SELECT owner_id, project_id, command_key FROM llm_command_aliases;

    CREATE FUNCTION maintain_llm_command_key() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'UPDATE' AND (OLD.owner_id, OLD.project_id, OLD.command_key)
                           = (NEW.owner_id, NEW.project_id, NEW.command_key) THEN
        RETURN NULL;
      END IF;
      IF TG_OP <> 'INSERT' THEN
        DELETE FROM public.llm_command_keys
          WHERE owner_id = OLD.owner_id AND project_id = OLD.project_id
            AND command_key = OLD.command_key;
      END IF;
      IF TG_OP <> 'DELETE' THEN
        INSERT INTO public.llm_command_keys VALUES (NEW.owner_id, NEW.project_id, NEW.command_key);
      END IF;
      RETURN NULL;
    END
    $$;
    """)
    for table in ("llm_operations", "llm_command_aliases"):
        # Claim only rows actually written. The FK prevents removing a live reservation.
        op.execute(f"""
        CREATE TRIGGER maintain_llm_command_key
          AFTER INSERT OR UPDATE OF owner_id, project_id, command_key OR DELETE ON {table}
          FOR EACH ROW EXECUTE FUNCTION maintain_llm_command_key();
        ALTER TABLE {table} ADD CONSTRAINT {table}_command_key_fk
          FOREIGN KEY (owner_id, project_id, command_key) REFERENCES llm_command_keys
          ON UPDATE RESTRICT ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;
        """)


def downgrade():
    raise RuntimeError("LLM command key migration is forward-only")
