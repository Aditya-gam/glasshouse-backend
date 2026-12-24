"""0020 — remediations: store how often the value was found, not a verdict.

Whether an option is proven now follows from counted attempts (`domain/remediation.is_proven`), so
the row keeps the counts: `attempts`, `found_before` and `found_after`. They come together or not at
all. Rows written earlier have none, and are never proven.

Dropped, because they were verdicts of the earlier rule: `significant` (the confidence drop beat a
noise margin) and `value_recovery_before` / `value_recovery_after` (found in at least half of the
attempts). The confidences and their intervals stay: they are shown once the adversary is
calibrated.

Guarded: `0001` builds fresh databases from the live model metadata, which already has the counts
and lacks the dropped columns.

Revision ID: 0020
Revises: 0018
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | None = "0018"  # re-point to 0019 when the branches are combined
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UPGRADE: tuple[str, ...] = (
    """
    ALTER TABLE remediations
        ADD COLUMN IF NOT EXISTS attempts integer,
        ADD COLUMN IF NOT EXISTS found_before integer,
        ADD COLUMN IF NOT EXISTS found_after integer,
        DROP COLUMN IF EXISTS significant,
        DROP COLUMN IF EXISTS value_recovery_before,
        DROP COLUMN IF EXISTS value_recovery_after
    """,
    "ALTER TABLE remediations DROP CONSTRAINT IF EXISTS ck_remediation_counts",
    # num_nulls, because a CHECK passes when a comparison with NULL makes it NULL
    """
    ALTER TABLE remediations ADD CONSTRAINT ck_remediation_counts CHECK (
        num_nulls(attempts, found_before, found_after) = 3
        OR (num_nulls(attempts, found_before, found_after) = 0 AND attempts > 0
            AND found_before BETWEEN 0 AND attempts AND found_after BETWEEN 0 AND attempts)
    )
    """,
)

# The older code reads the two recovery columns as plain booleans, so they are filled again: from
# the counts by its own rule, or as "still found" where there are none. `significant` can't be
# recomputed; false keeps it from calling anything proven. FORCE is lifted for the update because a
# migration has no user, and RLS would hide every row from an owner that can't bypass it.
_DOWNGRADE: tuple[str, ...] = (
    """
    ALTER TABLE remediations
        ADD COLUMN significant boolean,
        ADD COLUMN value_recovery_before boolean,
        ADD COLUMN value_recovery_after boolean
    """,
    "ALTER TABLE remediations NO FORCE ROW LEVEL SECURITY",
    """
    UPDATE remediations SET
        significant = false,
        value_recovery_before = COALESCE(found_before * 2 >= attempts, true),
        value_recovery_after = COALESCE(found_after * 2 >= attempts, true)
    """,
    "ALTER TABLE remediations FORCE ROW LEVEL SECURITY",
    "ALTER TABLE remediations DROP CONSTRAINT IF EXISTS ck_remediation_counts",
    """
    ALTER TABLE remediations
        DROP COLUMN attempts, DROP COLUMN found_before, DROP COLUMN found_after
    """,
)


def upgrade() -> None:
    for statement in _UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWNGRADE:
        op.execute(statement)
