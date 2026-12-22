"""0016 — the retention setting, and an expiry date for content that has none (W4, D8).

  - `users.retention` — `retain` (default) or `discard`. The user reads and changes it through the
    app role, which had no access to `users` until now. It gets exactly this: two columns to read,
    one to write, and by RLS only the caller's own row. RLS is not FORCED here, unlike on the owned
    tables: sign-in looks users up on the owner role before there is a user to scope to.
  - `items.expires_at` — set at ingest from now on. Content imported before that gets the same
    window, counted from when it was stored. Benchmark profiles hold no user's content and never
    expire.

Guarded: `0001` builds fresh databases from the live model metadata, which now includes the column.

Revision ID: 0016
Revises: 0015
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.config import get_retention_settings

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UPGRADE: tuple[str, ...] = (
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS retention text NOT NULL DEFAULT 'retain'",
    "ALTER TABLE users DROP CONSTRAINT IF EXISTS ck_users_retention",
    "ALTER TABLE users ADD CONSTRAINT ck_users_retention CHECK (retention IN ('retain','discard'))",
    "ALTER TABLE users ENABLE ROW LEVEL SECURITY",
    "CREATE POLICY users_self_scope ON users "
    "USING (id = app_user_id()) WITH CHECK (id = app_user_id())",
    "GRANT SELECT (id, retention), UPDATE (retention) ON users TO glasshouse_app",
)

_BACKFILL = sa.text(
    "UPDATE items SET expires_at = items.created_at + make_interval(days => :days) "
    "FROM profiles WHERE profiles.id = items.profile_id AND profiles.type = 'self' "
    "AND items.expires_at IS NULL"
)


def upgrade() -> None:
    for statement in _UPGRADE:
        op.execute(statement)
    # These tables force RLS on their owner too. Under an owner role that can't bypass it, the
    # update would match nothing, still succeed, and leave those posts without a date: fail instead.
    op.execute("SET LOCAL row_security = off")
    op.execute(_BACKFILL.bindparams(days=get_retention_settings().retention_days))
    op.execute("SET LOCAL row_security = on")


def downgrade() -> None:
    # The expiry dates stay: nothing before this revision reads them.
    op.execute("REVOKE ALL (id, retention) ON users FROM glasshouse_app")
    op.execute("DROP POLICY IF EXISTS users_self_scope ON users")
    op.execute("ALTER TABLE users DISABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS retention")  # its check goes with it
