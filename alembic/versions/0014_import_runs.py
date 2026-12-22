"""0014 — an import knows its run, its counts and its staged upload (W2, write-paths D1/D2/D3).

  - `run_id` — the `ingestion` run that processes the upload; the import's status is the run's.
  - `kept_count` / `dropped_count` — written when the run finishes, null until then.
  - `staging_object_ref` / `staging_key_ct` — where the encrypted upload waits for the worker, and
    its wrapped key (T2). Both are cleared once the object is deleted, so a non-null pair always
    means "an upload is still in the store".

RLS and the app role's grants on `import_sources` are table-wide (0002), so they cover the columns.
Guarded: `0001` builds fresh databases from the live model metadata, which now includes them.

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINTS: dict[str, str] = {
    "uq_import_sources_run_id": "UNIQUE (run_id)",
    "ck_import_counts": "CHECK (kept_count >= 0 AND dropped_count >= 0)",
    "ck_import_staging_pair": "CHECK ((staging_object_ref IS NULL) = (staging_key_ct IS NULL))",
}


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE import_sources
            ADD COLUMN IF NOT EXISTS run_id uuid REFERENCES runs (id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS kept_count integer,
            ADD COLUMN IF NOT EXISTS dropped_count integer,
            ADD COLUMN IF NOT EXISTS staging_object_ref text,
            ADD COLUMN IF NOT EXISTS staging_key_ct bytea
        """
    )
    # Dropped and re-added rather than guarded, like 0013: re-adding the same one is harmless.
    for name, definition in _CONSTRAINTS.items():
        op.execute(f"ALTER TABLE import_sources DROP CONSTRAINT IF EXISTS {name}")
        op.execute(f"ALTER TABLE import_sources ADD CONSTRAINT {name} {definition}")


def downgrade() -> None:
    # The constraints go with their columns. Uploads still staged stay in the store, unreadable:
    # their wrapped keys are dropped here.
    op.execute(
        """
        ALTER TABLE import_sources
            DROP COLUMN IF EXISTS staging_key_ct,
            DROP COLUMN IF EXISTS staging_object_ref,
            DROP COLUMN IF EXISTS dropped_count,
            DROP COLUMN IF EXISTS kept_count,
            DROP COLUMN IF EXISTS run_id
        """
    )
