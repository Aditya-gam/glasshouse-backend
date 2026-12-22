"""0015 — export_bundles: where a user's finished data export is stored, and until when (W5).

One row per finished `export` run: the object's path, its wrapped per-object key (T2, write-paths
D1), and the expiry. Not columns on `runs`: they apply to one run type, and `runs` is readable
wherever a run is polled, while these are needed only by the download and the purge.

RLS is stricter than one owner column: the row must name the scoped user AND a run that user can
see, so a bundle can never be filed under someone else's run. The app role can read and add bundles;
only the owner role deletes them (the purge), apart from the cascade from the run or the user.

Guarded: `0001` builds fresh databases from the live model metadata (which now includes this table),
so there only the indexes, the policy and the grant land here.

Revision ID: 0015
Revises: 0013
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0013"  # re-point to 0014 (W2) when the branches are combined
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCOPE = (
    "owner_user_id = app_user_id() "
    "AND EXISTS (SELECT 1 FROM runs WHERE runs.id = export_bundles.run_id)"
)

_UPGRADE: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS export_bundles (
        run_id uuid PRIMARY KEY REFERENCES runs (id) ON DELETE CASCADE,
        owner_user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        object_ref text NOT NULL,
        wrapped_key bytea NOT NULL,
        includes_special_category boolean NOT NULL,
        expires_at timestamptz NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_export_bundles_owner_user_id ON export_bundles (owner_user_id)",
    "CREATE INDEX IF NOT EXISTS idx_export_bundles_expires_at ON export_bundles (expires_at)",
    "ALTER TABLE export_bundles ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE export_bundles FORCE ROW LEVEL SECURITY",
    f"CREATE POLICY export_bundles_owner_scope ON export_bundles "
    f"USING ({_SCOPE}) WITH CHECK ({_SCOPE})",
    "GRANT SELECT, INSERT ON export_bundles TO glasshouse_app",
)


def upgrade() -> None:
    for statement in _UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS export_bundles")  # its policy, grants and indexes go with it
