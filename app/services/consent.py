"""The consent gate + grant/revoke (services-consent.md; CLAUDE.md rule 7; GDPR lawful basis).

No run starts without a valid, non-revoked `consents` row covering the subject + purpose. Deny by
default (security-privacy rule): missing or ambiguous consent → block. The gate lives in the service
layer so every caller — the API enqueue *and* the worker that executes the run — is gated; a worker
can never bypass it (workers.md). Art. 9 (special-category) inference, e.g. `birthplace`, needs its
own explicit consent, checked separately.

New processing also needs that consent to name the CURRENT policy text: after a text change, nothing
new starts until the user has agreed to the new one. What already exists stays available under the
older consent — reading results (Art. 9 values included), export, deletion, the account.

A grant or revoke and its audit event share the caller's transaction, so neither exists without the
other. A request that changes nothing (repeated grant, revoke of nothing) writes no event.
"""

from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_consent_settings
from app.repositories import consents as consents_repo
from app.repositories.audit_log import write_audit_event

Purpose = Literal["self_audit", "art9_inference", "decoy"]


class ConsentRequiredError(Exception):
    """The consent gate denied a run; mapped to 403 problem+json at the API edge."""

    def __init__(self, purpose: str) -> None:
        self.purpose = purpose
        super().__init__(f"no active consent for '{purpose}'")


class ConsentOutdatedError(ConsentRequiredError):
    """The caller did consent, but to an earlier policy text; a 403 with its own problem type.

    A subclass, so whatever stops a job for missing consent stops it for this too.
    """

    def __init__(self, purpose: str) -> None:
        super().__init__(purpose)
        self.args = (f"the consent for '{purpose}' is for an earlier policy version",)


class DecoyNotConfirmedError(Exception):
    """A decoy edit was requested without the mandatory per-use confirmation; mapped to 403.

    Distinct from a missing standing consent: even with `decoy` consent on file, each decoy edit
    needs an explicit per-use confirm so a falsehood is never auto-injected (text-remediation §2).
    """

    def __init__(self) -> None:
        super().__init__("decoy edit requires explicit per-use confirmation")


class StalePolicyVersionError(Exception):
    """A grant cited a policy version other than the current one; mapped to 409.

    The user agreed to text that is not (or no longer) the policy, so there is nothing valid to
    record (GDPR Art. 7(1)).
    """

    def __init__(self) -> None:
        super().__init__("policy_version is not the account's current_policy_version")


async def require_consent(conn: AsyncConnection, purpose: Purpose, *, hold: bool = False) -> None:
    """Block (raise) new processing unless the caller agreed to `purpose` under the current text.

    With `hold`, the answer stays true until `conn`'s transaction ends: a withdrawal waits for it.
    """
    policy_version = await consents_repo.get_active_policy_version(conn, purpose, hold=hold)
    if policy_version is None:
        raise ConsentRequiredError(purpose)
    if policy_version != get_consent_settings().current_policy_version:
        raise ConsentOutdatedError(purpose)


async def has_current_consent(conn: AsyncConnection, purpose: Purpose) -> bool:
    """`require_consent` as a yes/no, for a part of a job that is left out rather than refused."""
    try:
        await require_consent(conn, purpose)
    except ConsentRequiredError:
        return False
    return True


async def require_decoy(conn: AsyncConnection, *, confirmed: bool) -> None:
    """Fail closed unless BOTH decoy gates hold: the standing consent AND a per-use confirm.

    Two independent factors (defense-in-depth, text-remediation.md §2): the global `decoy` opt-in
    proves the user enabled decoy mode at all; the per-use `confirmed` proves they affirmed THIS
    specific falsehood — a decoy is never auto-injected (off by default). Deny on either. The
    per-use confirm is checked first (cheap, in-memory) before the DB round-trip for consent.
    """
    if not confirmed:
        raise DecoyNotConfirmedError()
    await require_consent(conn, "decoy")


async def has_special_category_consent(conn: AsyncConnection) -> bool:
    """Whether the user may be shown or given existing Art. 9 values; any policy version counts.

    Not for new inference: that is `has_current_consent(conn, "art9_inference")`.
    """
    return await consents_repo.has_active_consent(conn, "art9_inference")


async def grant_consent(
    conn: AsyncConnection, user_id: UUID, purpose: Purpose, *, policy_version: str
) -> None:
    """Record the user's consent to `purpose` under the current policy text; idempotent."""
    if policy_version != get_consent_settings().current_policy_version:
        raise StalePolicyVersionError()
    changed = await consents_repo.activate_consent(
        conn,
        user_id,
        purpose,
        policy_version=policy_version,
        special_category=purpose == "art9_inference",
    )
    if changed:
        await write_audit_event(
            conn, "consent_granted", {"purpose": purpose, "policy_version": policy_version}
        )


async def revoke_consent(conn: AsyncConnection, user_id: UUID, purpose: Purpose) -> None:
    """Withdraw consent to `purpose`; idempotent. Stops processing, deletes no data (erasure does).

    The gate reads this row at enqueue, when the worker starts, before every model call and when
    results are saved (`services/live_run`). So a revoke blocks new and queued runs and stops a
    running one: at most the model call in progress finishes, and nothing is saved.
    """
    policy_version = await consents_repo.revoke_active_consent(conn, user_id, purpose)
    if policy_version is not None:
        await write_audit_event(
            conn, "consent_revoked", {"purpose": purpose, "policy_version": policy_version}
        )
