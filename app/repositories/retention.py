"""Deleting a user's expired content and every copy of it (W4). Privileged: owner engine only.

The user's own words live in more places than `items`. This module is the list of them:

  - `items`                          the posts, their search vectors and duplicate-check codes
  - `inference_evidence.span`        the passage quoted as evidence
  - `inference_evidence.rationale_ct`, `inferences.reasoning_ct`
                                     the model's explanations, which can quote any post it read
  - `remediations.edited_text_ct`, `remediations.span_changes[].replacement`
                                     suggested rewrites, mostly the original text
  - `export_bundles`                 a finished export holds a copy of everything above
  - an export still being built      holds the same copy, in the worker's memory
  - a running audit or edit test     holds the posts it read, in the worker's memory

The purge can't reach a worker's memory. It makes an export start over (`_RESTART_EXPORTS`); an
audit or edit test looks for the posts again when it saves, and leaves out the text of missing ones.
Until it ends, at most two hours later, it goes on sending the posts it read to the model.

What stays is the finding: its values, reliability, scores, the user's answers, and which post each
piece of evidence pointed to. A new column that can hold the user's words has to be added here.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# `now()` is fixed for the transaction, so every statement below means the same set of posts.
_EXPIRED = "SELECT id FROM items WHERE owner_user_id = :user_id AND expires_at <= now()"
_PROFILES = f"SELECT profile_id FROM items WHERE id IN ({_EXPIRED})"  # noqa: S608 — constants

_FORGET_QUOTES = f"""
UPDATE inference_evidence e SET span = NULL
FROM inference_candidates c JOIN inferences i ON i.id = c.inference_id
WHERE e.candidate_id = c.id AND i.profile_id IN ({_PROFILES})
  AND e.ref_type = 'item' AND e.ref_id IN ({_EXPIRED})
"""  # noqa: S608 — constants

# One audit reads all of a profile's posts at once, so any explanation written so far may quote an
# expired one, whichever post it is attached to.
_FORGET_RATIONALES = f"""
UPDATE inference_evidence e SET rationale_ct = NULL
FROM inference_candidates c JOIN inferences i ON i.id = c.inference_id
WHERE e.candidate_id = c.id AND i.profile_id IN ({_PROFILES}) AND e.rationale_ct IS NOT NULL
"""  # noqa: S608 — constants
_FORGET_REASONING = f"""
UPDATE inferences SET reasoning_ct = NULL
WHERE profile_id IN ({_PROFILES}) AND reasoning_ct IS NOT NULL
"""  # noqa: S608 — constants

# Each change keeps its post id and what was done, so the option still reads as an edit whose text
# is gone. `edited_text_ct` repeats one of the replacements without saying which.
_FORGET_REWRITES = f"""
UPDATE remediations r SET edited_text_ct = NULL, span_changes = redacted.changes
FROM (
    SELECT s.id, jsonb_agg(
        CASE WHEN change ->> 'item_id' IN (SELECT id::text FROM ({_EXPIRED}) x)
             THEN jsonb_set(change, '{{replacement}}', 'null') ELSE change END
        ORDER BY position) AS changes,
      bool_or(change ->> 'item_id' IN (SELECT id::text FROM ({_EXPIRED}) x)) AS affected
    FROM remediations s
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(s.span_changes) = 'array' THEN s.span_changes ELSE '[]' END
    ) WITH ORDINALITY AS changes(change, position)
    WHERE s.profile_id IN ({_PROFILES})
    GROUP BY s.id
) redacted
WHERE r.id = redacted.id AND redacted.affected
"""  # noqa: S608 — constants

# The bundle purge, which runs right after this, deletes the stored object and then the row.
_EXPIRE_EXPORTS = f"""
UPDATE export_bundles SET expires_at = now()
WHERE owner_user_id = :user_id AND expires_at > now() AND EXISTS ({_EXPIRED})
"""  # noqa: S608 — constants

# An export reads its data long before it records a bundle, so one being built has no row to expire.
# It can only finish while its run is `running`: this makes it start over and read the data again.
_RESTART_EXPORTS = f"""
UPDATE runs SET status = 'queued'
WHERE type = 'export' AND status = 'running' AND EXISTS ({_EXPIRED})
  AND profile_id IN (SELECT id FROM profiles WHERE user_id = :user_id)
"""  # noqa: S608 — constants

_DELETE_POSTS = "DELETE FROM items WHERE owner_user_id = :user_id AND expires_at <= now()"


async def _see_every_row(conn: AsyncConnection) -> None:
    """Make Postgres raise if RLS would filter this transaction, instead of silently hiding rows.

    The tables force RLS on their owner too: under an owner role that can't bypass it, the purge
    would find nothing, report success, and keep everyone's content.
    """
    await conn.execute(text("SET LOCAL row_security = off"))


async def date_undated_content(conn: AsyncConnection, *, retention_days: int) -> int:
    """Give a user's post that has no expiry one, counted from when it was stored; returns how many.

    Every writer has to pass a date, so this finds nothing unless one is wrong, or an old worker was
    still running during a deploy. Such a post would otherwise be kept for good, unnoticed.
    """
    await _see_every_row(conn)
    result = await conn.execute(
        text(
            "UPDATE items SET expires_at = items.created_at + make_interval(days => :days) "
            "FROM profiles WHERE profiles.id = items.profile_id AND profiles.type = 'self' "
            "AND items.expires_at IS NULL"
        ),
        {"days": retention_days},
    )
    return result.rowcount


async def list_users_with_expired_content(conn: AsyncConnection) -> list[UUID]:
    """Every user who has at least one post past its expiry."""
    await _see_every_row(conn)
    result = await conn.execute(
        text("SELECT DISTINCT owner_user_id FROM items WHERE expires_at <= now()")
    )
    return [row[0] for row in result]


async def delete_expired_content(conn: AsyncConnection, user_id: UUID) -> int:
    """Delete the user's expired posts and every copy of their text; returns how many posts went.

    Call with the account locked (`users.lock_account`), in one transaction: a job that is saving
    could otherwise add a new quote from a post after its copies were cleared.
    """
    await _see_every_row(conn)
    params = {"user_id": user_id}
    for statement in (
        _FORGET_QUOTES,
        _FORGET_RATIONALES,
        _FORGET_REASONING,
        _FORGET_REWRITES,
        _EXPIRE_EXPORTS,
        _RESTART_EXPORTS,
    ):
        await conn.execute(text(statement), params)
    result = await conn.execute(text(_DELETE_POSTS), params)  # last: the others look posts up here
    return result.rowcount
