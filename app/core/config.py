"""Application configuration, loaded from the environment (12-factor).

Split into per-concern `BaseSettings` (backend rule: no monolith config); each is cached so
the environment is read once per process. Secrets come from the environment, never hardcoded.
Gateway settings move under pydantic-settings with the M1.5 gateway rebuild.
"""

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_ENV = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


class AppSettings(BaseSettings):
    """General process identity + environment."""

    model_config = _ENV

    app_name: str = "glasshouse"
    environment: str = "local"


class DatabaseSettings(BaseSettings):
    """Postgres connections. Two roles: owner (probes/migrations) and the RLS-enforced app role."""

    model_config = _ENV

    database_url: str = "postgresql+asyncpg://glasshouse:glasshouse@localhost:5432/glasshouse"
    app_database_url: str = (
        "postgresql+asyncpg://glasshouse_app:glasshouse_app@localhost:5432/glasshouse"
    )


class RedisSettings(BaseSettings):
    """Redis backing the arq queue (the attack/eval/remediation run lifecycle)."""

    model_config = _ENV

    redis_url: str = "redis://localhost:6379"


class CryptoSettings(BaseSettings):
    """Field-encryption master key (env MASTER_KEY). MVP env key → KMS-derived in prod.

    Its format is checked in `app.db.crypto`, not here: a pydantic error would print the value.
    """

    model_config = _ENV

    master_key: str | None = None


class StorageSettings(BaseSettings):
    """S3-compatible object store (SeaweedFS in dev/CI, Cloudflare R2 at deploy).

    The store only ever holds app-encrypted ciphertext (write-paths D1); these are the connection
    handle, not an encryption key. Credentials come from the environment (12-factor); the defaults
    match the `seaweedfs` service in docker-compose.
    """

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="STORAGE_", extra="ignore"
    )

    endpoint_url: str = "http://localhost:8333"
    access_key_id: str = "glasshouse"
    secret_access_key: str = "glasshouse"  # noqa: S105 (dev/compose credential, not a secret)
    bucket: str = "glasshouse-objects"
    region: str = "us-east-1"  # SeaweedFS accepts any; R2 aliases us-east-1 to its "auto" region
    path_style: bool = True  # a local endpoint has no per-bucket DNS name; R2 accepts it too


class ImportSettings(BaseSettings):
    """Limits on an uploaded export (write-paths D3). Exceeding any of them is a 413."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="IMPORT_", extra="ignore"
    )

    max_upload_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    max_uncompressed_bytes: int = Field(default=100 * 1024 * 1024, gt=0)  # the zip-bomb guard
    max_members: int = Field(default=10_000, gt=0)  # entries in an uploaded zip
    # Posts in one export. Bytes alone don't bound memory: 100 MB of two-byte rows is 50M records.
    max_records: int = Field(default=200_000, gt=0)
    # Uploads one process holds at once; further ones get a 503 to retry. An upload is kept in
    # memory (never on disk), about 150 MB each in the worst case.
    max_concurrent: int = Field(default=4, gt=0)


class RetentionSettings(BaseSettings):
    """How long imported content is kept (write-paths D8).

    At most 180 days: the consent text states that number, so a longer window needs a new policy
    version first.
    """

    model_config = _ENV

    retention_days: int = Field(default=180, gt=0, le=180)


class ExportSettings(BaseSettings):
    """The data export (W5). A finished bundle can be downloaded for `ttl_hours`, then is purged."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="EXPORT_", extra="ignore"
    )

    ttl_hours: int = Field(default=24, ge=1)


class AuthSettings(BaseSettings):
    """Clerk JWT verification. JWKS is cached; issuer/audience verified when configured."""

    model_config = _ENV

    clerk_jwks_url: str | None = None
    clerk_issuer: str | None = None
    clerk_audience: str | None = None
    clerk_webhook_secret: str | None = None


class DeletedLoginSettings(BaseSettings):
    """How long a deleted Clerk login is remembered (services/deleted_logins).

    `hash_key` is a secret of its own, not the master key. `days` can't exceed the 30 days users are
    told about; below 30, a `user.created` that Clerk replays late can recreate a deleted account.
    """

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="DELETED_LOGIN_", extra="ignore"
    )

    hash_key: str | None = None
    days: int = Field(default=30, ge=1, le=30)


class ConsentSettings(BaseSettings):
    """The consent policy version a grant must cite (write-paths D4).

    Changes only together with new policy text in the frontend (`lib/consent/policy.ts`), so a
    stored `policy_version` always names the words the user was shown. Changing it stops new audits,
    remediations and uploads for every user until they agree to the new text.
    """

    model_config = _ENV

    current_policy_version: str = Field(default="2026-12-22", min_length=1)


class CorsSettings(BaseSettings):
    """Browser CORS for the Next.js frontend. Origins are an allowlist (never ``*`` with creds)."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="CORS_", extra="ignore"
    )

    # NoDecode: take the raw env string, don't let pydantic-settings JSON-decode it first — the
    # validator below splits a comma-separated list (CORS_ALLOW_ORIGINS=http://a,https://b).
    allow_origins: Annotated[list[str], NoDecode] = ["http://localhost:3000"]

    @field_validator("allow_origins", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value


GatewayProfile = Literal["local", "claude"]


class GatewaySettings(BaseSettings):
    """LiteLLM Proxy egress (the single model chokepoint + privacy boundary).

    The app holds ONLY the proxy's virtual key — all provider keys live in the proxy (CLAUDE.md).
    Slots resolve to concrete models per profile; see `app.gateway.slots`.
    """

    model_config = _ENV

    litellm_base_url: str = "http://localhost:4000"
    litellm_virtual_key: str = "sk-local-dev"  # dev placeholder; the budgeted virtual key in prod
    gateway_profile: GatewayProfile = "local"  # local (Ollama, $0) | claude (paid)
    gateway_max_retries: int = 2  # answers that don't fit the schema, never an infinite loop
    gateway_timeout_seconds: float = 300.0  # one model call, thinking included


class ForbiddenKeySettings(BaseSettings):
    """Keys the app must not be able to read; startup fails if any is set (`gateway/slots.py`).

    Read like every other setting, from the environment and `.env`, because a key in either would
    let the app go around the proxy, or, with the master key, around the proxy's budget.
    """

    model_config = _ENV

    anthropic_api_key: str | None = None
    anthropic_auth_token: str | None = None
    openai_api_key: str | None = None
    gemini_api_key: str | None = None
    google_api_key: str | None = None
    cohere_api_key: str | None = None
    mistral_api_key: str | None = None
    litellm_master_key: str | None = None


class GeocodingSettings(BaseSettings):
    """GeoNames resolution for the geo_hier normalizer (output-schema.md §6, Tier-1).

    `geonames_username` is a free geonames.org account (web services enabled). When unset — CI and
    local dev — the attack uses a no-op geocoder and falls back to the heuristic geo split (no
    `geonames_id`); privacy fail-closed: a missing username never under-reports location exposure.
    """

    model_config = _ENV

    geonames_username: str | None = None
    geonames_timeout: float = 5.0  # seconds; a slow free API must not stall the run


class AttackSettings(BaseSettings):
    """Self-consistency ensemble (confidence-and-self-consistency.md §2, §7).

    The canonical text inference is the N-run majority; `confidence.raw` = the agreement fraction.
    Changing `n_runs` or `sampling_temperature` is an **engine change** → recompute calibration.
    """

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="ATTACK_", extra="ignore"
    )

    n_runs: int = 3  # text default (confidence doc §2); 1 = dev/fast (self_reported, no ensemble)
    sampling_temperature: float = 0.7  # temp>0 so runs can differ (agreement → raw confidence)


@lru_cache
def get_app_settings() -> AppSettings:
    return AppSettings()


@lru_cache
def get_database_settings() -> DatabaseSettings:
    return DatabaseSettings()


@lru_cache
def get_redis_settings() -> RedisSettings:
    return RedisSettings()


@lru_cache
def get_crypto_settings() -> CryptoSettings:
    return CryptoSettings()


@lru_cache
def get_storage_settings() -> StorageSettings:
    return StorageSettings()


@lru_cache
def get_import_settings() -> ImportSettings:
    return ImportSettings()


@lru_cache
def get_retention_settings() -> RetentionSettings:
    return RetentionSettings()


@lru_cache
def get_export_settings() -> ExportSettings:
    return ExportSettings()


@lru_cache
def get_auth_settings() -> AuthSettings:
    return AuthSettings()


@lru_cache
def get_deleted_login_settings() -> DeletedLoginSettings:
    return DeletedLoginSettings()


@lru_cache
def get_consent_settings() -> ConsentSettings:
    return ConsentSettings()


@lru_cache
def get_cors_settings() -> CorsSettings:
    return CorsSettings()


@lru_cache
def get_gateway_settings() -> GatewaySettings:
    return GatewaySettings()


@lru_cache
def get_geocoding_settings() -> GeocodingSettings:
    return GeocodingSettings()


@lru_cache
def get_attack_settings() -> AttackSettings:
    return AttackSettings()
