"""0011 — consent write path: `write_audit_event` + one active consent per purpose.

W1 (write-paths D4/D6) turns consent into something a user can change, which needs two guarantees
from the database:

  - `write_audit_event(action, detail)` — the app role has no privilege on `audit_log`, and gets
    EXECUTE on this SECURITY DEFINER function only. It can add an event and nothing else, so the
    table is append-only by construction. The user comes from the RLS context (`app_user_id()`),
    never from an argument, and a call without one is refused.
  - `uq_consents_active` — at most one non-revoked row per (user, purpose). Concurrent grants then
    collapse to one row, and a revoke can't leave a second active row behind.

Guarded: `0001` builds fresh databases from the live model metadata, which now includes the index,
so it only lands here on databases migrated before the model change. Such a database may already
hold duplicates (nothing prevented them); all but the newest are revoked first — never deleted, a
consent row is evidence.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Hardening: names are schema-qualified and pg_temp is pinned last. Left out of search_path, the
# caller's temp schema is searched FIRST, so a temp table named `audit_log` would capture the insert
# (and its triggers would run as the owner).
_WRITE_AUDIT_EVENT_FN = """
CREATE OR REPLACE FUNCTION write_audit_event(p_action text, p_detail jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE v_user_id uuid := public.app_user_id();
BEGIN
    IF v_user_id IS NULL THEN
        RAISE EXCEPTION 'write_audit_event requires a user context'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    INSERT INTO public.audit_log (user_id, action, detail)
    VALUES (v_user_id, p_action, p_detail);
END;
$$
"""

_REVOKE_DUPLICATE_CONSENTS = """
UPDATE consents SET revoked_at = now()
WHERE revoked_at IS NULL AND EXISTS (
    SELECT 1 FROM consents newer
    WHERE newer.user_id = consents.user_id
      AND newer.purpose = consents.purpose
      AND newer.revoked_at IS NULL
      AND (newer.granted_at, newer.id) > (consents.granted_at, consents.id)
)
"""

_UNIQUE_ACTIVE_CONSENT = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_consents_active
    ON consents (user_id, purpose) WHERE revoked_at IS NULL
"""


def upgrade() -> None:
    op.execute(_WRITE_AUDIT_EVENT_FN)
    op.execute("REVOKE ALL ON FUNCTION write_audit_event(text, jsonb) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION write_audit_event(text, jsonb) TO glasshouse_app")
    op.execute(_REVOKE_DUPLICATE_CONSENTS)
    op.execute(_UNIQUE_ACTIVE_CONSENT)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_consents_active")
    op.execute("DROP FUNCTION IF EXISTS write_audit_event(text, jsonb)")
