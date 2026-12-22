"""0012 — inference_feedback: the user's confirm/deny of a ranked candidate (W6, write-paths D7).

One row per (inference, candidate). It stores ids and a boolean, never the candidate's value, so a
special-category value is not written a second time. The composite FK makes a candidate from another
inference unstorable, whoever writes the row; it needs `UNIQUE (inference_id, id)` on
`inference_candidates`, whose index also serves the lookups of the plain `inference_id` index from
`0001`, so that one is dropped (same reasoning as `0007`).

RLS is the child pattern from `0002`: visible and writable only through the parent inference. The
app role gets no DELETE: rows leave through the cascade from the inference (and so from the user).

Guarded: `0001` builds fresh databases from the live model metadata (which now includes this table),
so there only the policy, the grant and the index drop land here.

Revision ID: 0012
Revises: 0010
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
# 0011 (consent/account, W1) is built in parallel: re-point this to "0011" when the branches meet.
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCOPE = "EXISTS (SELECT 1 FROM inferences WHERE inferences.id = inference_feedback.inference_id)"

_UPGRADE: tuple[str, ...] = (
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT FROM pg_constraint
            WHERE conname = 'uq_inference_candidates_inference_id_id'
              AND conrelid = 'inference_candidates'::regclass
        ) THEN
            ALTER TABLE inference_candidates ADD CONSTRAINT uq_inference_candidates_inference_id_id
                UNIQUE (inference_id, id);
        END IF;
    END $$
    """,
    "DROP INDEX IF EXISTS idx_inference_candidates_inference_id",
    """
    CREATE TABLE IF NOT EXISTS inference_feedback (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        inference_id uuid NOT NULL REFERENCES inferences (id) ON DELETE CASCADE,
        candidate_id uuid NOT NULL,
        confirmed boolean NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_inference_feedback_inference_candidate UNIQUE (inference_id, candidate_id),
        CONSTRAINT fk_inference_feedback_candidate FOREIGN KEY (inference_id, candidate_id)
            REFERENCES inference_candidates (inference_id, id) ON DELETE CASCADE
    )
    """,
    "ALTER TABLE inference_feedback ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE inference_feedback FORCE ROW LEVEL SECURITY",
    f"CREATE POLICY inference_feedback_owner_scope ON inference_feedback "
    f"USING ({_SCOPE}) WITH CHECK ({_SCOPE})",
    "GRANT SELECT, INSERT, UPDATE ON inference_feedback TO glasshouse_app",
)

_DOWNGRADE: tuple[str, ...] = (
    "DROP TABLE IF EXISTS inference_feedback",  # its policy, grants and constraints go with it
    "CREATE INDEX IF NOT EXISTS idx_inference_candidates_inference_id "
    "ON inference_candidates (inference_id)",
    "ALTER TABLE inference_candidates "
    "DROP CONSTRAINT IF EXISTS uq_inference_candidates_inference_id_id",
)


def upgrade() -> None:
    for statement in _UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in _DOWNGRADE:
        op.execute(statement)
