"""0018 — deleted_logins: a keyed hash of each deleted Clerk id, kept for 30 days.

Lets the webhook ignore a `user.created` that arrives after the deletion (services/deleted_logins).
The table must outlive the user, so it has no foreign key and holds nothing but the hash and its
expiry. The app role gets no grant. Row-level security is on with no policy, so a grant added by
mistake would still show it nothing; it is not forced, because the owner role has to use the table.

Guarded: `0001` builds fresh databases from the live model metadata, which now includes this table.

Revision ID: 0018
Revises: 0015
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UPGRADE: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS deleted_logins (
        login_hmac text PRIMARY KEY,
        expires_at timestamptz NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_deleted_logins_expires_at ON deleted_logins (expires_at)",
    "ALTER TABLE deleted_logins ENABLE ROW LEVEL SECURITY",
)


def upgrade() -> None:
    for statement in _UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS deleted_logins")
