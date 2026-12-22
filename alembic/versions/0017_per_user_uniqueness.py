"""0017 — one `self` profile per user, and idempotency keys unique per user.

Two rules the application assumed and the database did not enforce:

  - `uq_profiles_self_user` — one `self` profile per user. Two first requests at the same time each
    found none and each created one, which split the user's data between them.
  - `uq_runs_profile_id_idempotency_key` — a client's `Idempotency-Key` only has to be unique among
    that user's own runs. The old constraint covered every user, so a second user sending the same
    key got a 500. A run points at a profile, not a user; with one profile per user that is the
    same thing.

Existing duplicate profiles are merged into the oldest one. Every foreign key to `profiles`
cascades on delete, so the rows move first and the empty profile goes last. The tables come from the
catalog rather than from a list, because one missing from a list would lose its rows. One thing
can't be repaired: an item's dedupe HMAC includes its old profile id, so importing the same post
again after a merge stores it a second time.

These tables force RLS on their owner too, and a migration has no user, so without lifting that an
owner role that can't bypass RLS would find nothing to merge. It is restored in the same
transaction.

Revision ID: 0017
Revises: 0015
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | None = "0015"  # re-point to 0016 (W4) when the branches are combined
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MERGE_SELF_PROFILES = """
DO $$
DECLARE
    forced regclass[];
    tbl regclass;
    child record;
BEGIN
    SELECT array_agg(oid::regclass) INTO forced FROM pg_class
    WHERE relforcerowsecurity AND (
        oid = 'profiles'::regclass
        OR oid IN (SELECT conrelid FROM pg_constraint
                   WHERE contype = 'f' AND confrelid = 'profiles'::regclass)
    );
    FOREACH tbl IN ARRAY forced LOOP
        EXECUTE format('ALTER TABLE %s NO FORCE ROW LEVEL SECURITY', tbl);
    END LOOP;

    CREATE TEMP TABLE merged_profiles ON COMMIT DROP AS
    SELECT id, keeper FROM (
        SELECT id, first_value(id) OVER (PARTITION BY user_id ORDER BY created_at, id) AS keeper
        FROM profiles WHERE type = 'self' AND user_id IS NOT NULL
    ) ranked WHERE id <> keeper;

    FOR child IN
        SELECT c.conrelid::regclass AS tbl, a.attname AS col
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND c.confrelid = 'profiles'::regclass
    LOOP
        EXECUTE format('UPDATE %s AS t SET %I = m.keeper FROM merged_profiles m WHERE t.%I = m.id',
                       child.tbl, child.col, child.col);
    END LOOP;
    DELETE FROM profiles USING merged_profiles m WHERE profiles.id = m.id;

    FOREACH tbl IN ARRAY forced LOOP
        EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', tbl);
    END LOOP;
END $$
"""

_UPGRADE: tuple[str, ...] = (
    _MERGE_SELF_PROFILES,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_profiles_self_user "
    "ON profiles (user_id) WHERE type = 'self'",
    "ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_idempotency_key_key",
    # Dropped and re-added, not guarded: on a fresh database `0001` already built it.
    "ALTER TABLE runs DROP CONSTRAINT IF EXISTS uq_runs_profile_id_idempotency_key",
    "ALTER TABLE runs ADD CONSTRAINT uq_runs_profile_id_idempotency_key "
    "UNIQUE (profile_id, idempotency_key)",
)

# The older rule can't hold keys that two users share by now; the oldest run keeps its key.
_DOWNGRADE: tuple[str, ...] = (
    "ALTER TABLE runs DROP CONSTRAINT IF EXISTS uq_runs_profile_id_idempotency_key",
    "ALTER TABLE runs NO FORCE ROW LEVEL SECURITY",
    "UPDATE runs SET idempotency_key = NULL WHERE EXISTS ("
    "  SELECT 1 FROM runs older WHERE older.idempotency_key = runs.idempotency_key "
    "  AND (older.created_at, older.id) < (runs.created_at, runs.id))",
    "ALTER TABLE runs FORCE ROW LEVEL SECURITY",
    "ALTER TABLE runs ADD CONSTRAINT runs_idempotency_key_key UNIQUE (idempotency_key)",
    "DROP INDEX IF EXISTS uq_profiles_self_user",
)


def upgrade() -> None:
    for statement in _UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWNGRADE:
        op.execute(statement)
