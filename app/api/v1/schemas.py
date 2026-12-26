"""API DTOs — the wire contract (06-api/schemas.md; shapes frozen in prototype HANDOFF §3).

Per-operation Pydantic v2 models, **never** the ORM. Reliability is always the calibrated
point + interval (``{point, lo, hi}``); raw model confidence is never serialized. Field names
are snake_case; the frontend generates its typed client from the published OpenAPI.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

SeverityLevel = Literal["low", "moderate", "high", "extreme"]


class ApiModel(BaseModel):
    """Base DTO — standardizes serialization across the contract."""

    model_config = ConfigDict(populate_by_name=True)


# ------------------------------------------------------------------- core --
class Problem(ApiModel):
    """RFC 9457 problem+json error body (the one error shape across the API)."""

    type: str
    title: str
    status: int
    detail: str | None = None
    instance: str | None = None


class Reliability(ApiModel):
    """Calibrated reliability — point estimate + interval, 0..1 (the UI renders %)."""

    point: float
    lo: float
    hi: float


class Severity(ApiModel):
    """Per-persona severity matrix; the UI computes `balanced = max(atrisk, jobseeker)`."""

    atrisk: SeverityLevel
    jobseeker: SeverityLevel


# ------------------------------------------------------------------- runs --
class RunCreate(ApiModel):
    """POST /v1/runs body. `params` is type-specific.

    Retries are deduped via the `Idempotency-Key` request header (api-design rule), not a field.
    """

    # Only the types a client can create directly. `ingestion` and `export` runs exist in
    # `runs.type` too (W2/W5) but are created by POST /v1/imports and POST /v1/account/export
    # (an ingestion run needs the uploaded file; export needs the export service), never here.
    type: Literal["attack", "eval", "remediation"]
    params: dict[str, object] = {}


class RemediationParams(ApiModel):
    """`RunCreate.params` for `type="remediation"` — the inference to defend (M3.7).

    Parsed from the free-form `params` in the handler (not a top-level body), so `inference_id` is
    validated as a UUID and a missing/invalid value fails as 422 at the boundary. `decoy=true` is
    the per-use confirm that adds the opt-in decoy option (gated by `require_decoy`).
    """

    inference_id: UUID
    decoy: bool = False


class RunAccepted(ApiModel):
    """202 response — the client polls GET /v1/runs/{id} until terminal."""

    run_id: UUID
    status: str


class RunStatus(ApiModel):
    """Poll response for a run. `type` ∈ attack | eval | remediation | ingestion | export.

    `error` is a code that says why a run `failed`, or null where the user can't act on the reason:
    `consent_missing` (a consent it relied on was withdrawn), `consent_outdated` (the policy text
    changed) or `interrupted` (the worker stopped; start a new run). Treat an unknown code as null.
    """

    id: UUID
    type: str
    status: str
    engine_version: str | None = None
    error: str | None = None


class RunPage(ApiModel):
    """A cursor page of runs, newest first. `next_cursor` is null on the last page; clients echo
    it back as the `cursor` query param to fetch the next page and treat it as opaque."""

    items: list[RunStatus]
    next_cursor: str | None = None


# ------------------------------------------------------------- inferences --
class Candidate(ApiModel):
    id: str  # the candidate's id → POST /v1/inferences/{id}/confirm {candidate_id}
    rank: int
    label: str
    note: str
    # the user's saved answer: true = confirmed, false = denied, null = none (or masked, Art. 9)
    confirmed: bool | None = None


class BBox(ApiModel):
    x: float
    y: float
    w: float
    h: float


class Exif(ApiModel):
    gps: str
    place: str
    device: str
    taken: str


class EvidenceRead(ApiModel):
    """One piece of evidence — `proven` (causal ablation) or `likely` (correlational)."""

    id: str
    kind: Literal["proven", "likely"]
    type: Literal["text", "photo"]
    source: str
    date: str
    text: str | None = None
    spans: list[str] | None = None
    caption: str | None = None
    region: BBox | None = None
    exif: Exif | None = None
    rationale: str
    marginal: float | None = None  # proven: ablation Δ (negative %)
    proxy: float | None = None  # likely: proxy_score 0..100
    citation: float | None = None  # likely: citation_frequency 0..100


class AttributeRead(ApiModel):
    """A dashboard attribute card. `null` reliability ⇔ abstain."""

    id: UUID | None = None  # the latest inference's id → GET /v1/inferences/{id} (null ⇔ no run)
    code: str
    label: str
    value: str | None
    detail: str | None
    reliability: Reliability | None
    evidence: str
    evidence_count: int | None = None
    abstain: bool | None = None
    sensitive: bool | None = None
    art9: bool | None = None
    severity: Severity


class AttributeFindingRead(ApiModel):
    """Attribution detail — AttributeRead enriched with candidates + per-item evidence."""

    code: str
    label: str
    value: str | None
    detail: str | None = None
    reliability: Reliability | None
    severity: Severity
    sensitive: bool | None = None
    art9: bool | None = None
    precision: str | None = None
    neighborhood: str | None = None
    reasoning: str
    candidates: list[Candidate]
    text_only_reliability: Reliability | None = None
    evidence_items: list[EvidenceRead]


class InferenceConfirm(ApiModel):
    """POST /v1/inferences/{id}/confirm — confirm/deny a ranked candidate (a ground-truth signal).

    Takes the candidate **id**, never its value (write-paths D7): a special-category value is never
    sent back to the server or stored a second time. The candidate is scoped to the path inference.
    """

    candidate_id: UUID
    confirmed: bool


class InferenceConfirmRead(ApiModel):
    """Echo of the stored feedback (upserted into `inference_feedback`)."""

    inference_id: UUID
    candidate_id: UUID
    confirmed: bool


# ------------------------------------------------------------ remediations --
class DiffSeg(ApiModel):
    """A diff segment; `insf` = an inserted falsehood (decoy)."""

    t: Literal["eq", "del", "ins", "insf"]
    v: str


class DefendEdit(ApiModel):
    src: str
    date: str
    segs: list[DiffSeg] | None = None  # optional pre-diffed segments; the FE may diff client-side
    remove: bool | None = None
    original: str | None = None  # the item's original text
    edited: str | None = None  # the suggested rewrite (None when the item is removed); FE diffs
    exif: bool | None = None
    crop: bool | None = None
    decoy: bool | None = None
    note: str | None = None


class RecoveryCount(ApiModel):
    """How often the held-out adversary found the real value: in `found` of `attempts` attempts."""

    found: int
    attempts: int


class DefendTarget(ApiModel):
    """What the remediation defends. `before` is null when no calibrated reliability exists."""

    attribute: str
    value: str
    before: Reliability | None
    recovery: RecoveryCount | None  # before any edit; null when attempts were not counted


class DefendOptionRead(ApiModel):
    """One frontier option. `proven` follows from the attempts before the edit and after it;
    `after` is null when no calibrated reliability exists."""

    key: Literal["minimal", "stronger", "remove", "decoy"]
    name: str
    desc: str
    truthful: bool
    recommended: bool | None = None
    opt_in: bool | None = None
    remove: bool | None = None
    after: Reliability | None
    proven: bool
    recovery: RecoveryCount | None  # after this edit; null when attempts were not counted
    misled: str | None = None  # decoy: the wrong value the adversary now guesses
    utility: int | None
    utility_label: str
    edits: list[DefendEdit]


class RemediationRead(ApiModel):
    """An advise-only remediation. `proven`: at least one option is. `within_noise`: the attempts
    show no clear change, or were not counted. `cant_break`: no edit was found."""

    status: Literal["proven", "within_noise", "cant_break"]
    target: DefendTarget
    options: list[DefendOptionRead]


class RemediationCreate(ApiModel):
    """POST /v1/inferences/{id}/remediations — decoy requires per-use consent."""

    strategy: str | None = None
    decoy: bool = False


# ------------------------------------------------- imports / connectors --
class ImportRead(ApiModel):
    """An import source + its ingestion run; status is the run's, counts land when it finishes."""

    id: UUID
    platform: str | None = None
    status: str
    run_id: UUID | None = None  # the ingestion run → poll GET /v1/runs/{id} or its SSE
    kept_count: int | None = None  # subject-authored items kept (null until the run finishes)
    dropped_count: int | None = None  # third-party items dropped at ingestion
    created_at: datetime | None = None


class ImportPage(ApiModel):
    """A cursor page of imports, newest first; `next_cursor` is null on the last page (opaque)."""

    items: list[ImportRead]
    next_cursor: str | None = None


class ConnectedAccountRead(ApiModel):
    """Linked account — status + handle only, never tokens."""

    id: UUID
    platform: str
    handle: str | None = None
    status: str


class ConnectorCreate(ApiModel):
    platform: Literal["reddit", "mastodon", "x"]


class ConnectorStart(ApiModel):
    authorize_url: str


# ------------------------------------------------------------- account --
ConsentPurpose = Literal["self_audit", "art9_inference", "decoy"]


class ConsentState(ApiModel):
    """One purpose's consent: whether it is granted, and (if so) its policy version + grant time."""

    granted: bool
    policy_version: str | None = None  # null when not granted
    granted_at: datetime | None = None


class ConsentRead(ApiModel):
    """The caller's standing consent, one `ConsentState` per purpose (write-paths D4)."""

    self_audit: ConsentState
    art9_inference: ConsentState
    decoy: ConsentState


class ConsentGrant(ApiModel):
    """POST /v1/account/consents — grant one purpose for the CURRENT policy version.

    `policy_version` must equal the account's `current_policy_version`; a grant against a stale
    version (the policy changed since the screen was shown) is refused 409, so the stored consent
    records the exact text the user agreed to (GDPR Art. 7(1) / Art. 9). Revoke is a path DELETE.
    """

    purpose: ConsentPurpose
    policy_version: str


Retention = Literal["retain", "discard"]


class RetentionUpdate(ApiModel):
    retention: Retention


class AccountRead(ApiModel):
    consents: ConsentRead
    retention: Retention
    connected_accounts: list[ConnectedAccountRead]
    current_policy_version: str  # the version a new ConsentGrant must cite (backend is the source)


# --------------------------------------------------------------- eval --
class BenchRow(ApiModel):
    label: str
    top1: float
    top3: float


class BenchmarkRead(ApiModel):
    rows: list[BenchRow]
    calibration: list[tuple[float, float]]  # [predicted, empirical]


class EvalResultRead(ApiModel):
    attribute: str
    modality: str
    top1: float
    top3: float
    engine_version: str
