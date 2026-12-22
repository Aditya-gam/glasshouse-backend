"""0013 — `ingestion` and `export` run types (write-paths D2).

Uploads and data exports are runs, so they reuse the existing polling and SSE. `POST /v1/imports`
(W2) and `POST /v1/account/export` (W5) create them; `POST /v1/runs` still accepts only the three
older types. Dropped and re-added rather than guarded: on a fresh database `0001` already built the
wider check from the live model metadata, and re-adding the same check is harmless.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE runs DROP CONSTRAINT IF EXISTS ck_runs_type")
    op.execute(
        "ALTER TABLE runs ADD CONSTRAINT ck_runs_type "
        "CHECK (type IN ('attack','eval','remediation','ingestion','export'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE runs DROP CONSTRAINT IF EXISTS ck_runs_type")
    # NOT VALID: existing ingestion/export runs stay; only new rows are held to the older list.
    op.execute(
        "ALTER TABLE runs ADD CONSTRAINT ck_runs_type "
        "CHECK (type IN ('attack','eval','remediation')) NOT VALID"
    )
