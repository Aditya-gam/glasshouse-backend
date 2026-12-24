# Glasshouse — Backend

![CI](https://img.shields.io/github/actions/workflow/status/Aditya-gam/glasshouse-backend/ci.yml?label=CI) ![python](https://img.shields.io/badge/python-3.12-3776AB) ![license](https://img.shields.io/badge/license-MIT-blue)

FastAPI service for the **Attack → Measure → Defend** engine. Part of the
[glasshouse](../Privacy-Exposure-App) project — the full spec (`docs/`) and the
UI prototype live in the hub repo.

## Develop
```bash
make sync        # install dependencies (uv)
make hooks       # install the pre-commit git hooks (once)
cp .env.example .env   # once; then set MASTER_KEY (openssl rand -hex 32), the API and the worker need it to start
make dev         # Postgres + Redis + SeaweedFS + worker + hot-reload API → http://localhost:8000/healthz
make test        # pytest (spins real Postgres + SeaweedFS via testcontainers — Docker must be running)
make check       # ruff (lint+format) + mypy --strict
```
The model egress (LiteLLM Proxy + Ollama) is declared under the `gateway` compose profile and
wired up at T3/M1.5: `docker compose --profile gateway up`. See `docs/` in the hub for the spec.

Files are kept in an S3-compatible object store: SeaweedFS from `docker-compose.yml` locally,
Cloudflare R2 at deploy. `app/services/objects.py` encrypts every object before it leaves the process
(AES-256-GCM, one key per object, wrapped in Postgres under the user's key), so the store holds only
ciphertext and deleting the user's key makes their objects unreadable. The `STORAGE_*` variables in
`.env.example` default to the local service.

The worker (`arq app.workers.queue.WorkerSettings`) runs the queued imports, audits and exports, and two
hourly jobs. One of them deletes imported content `RETENTION_DAYS` (180) after it was stored, along
with every quote, explanation and rewrite made from it; findings stay. The consent text promises
this, so a deployment without a running worker breaks it. `app/repositories/retention.py` lists every
place the content is copied to: a new column that can hold a user's words has to be added there.

Interactive API reference: **`/scalar`** (rendered from the OpenAPI schema); FastAPI's `/docs` and `/redoc` are also available.

## Architecture
Clean / hexagonal layering — dependencies point inward; SQL lives only in `repositories/`, the
`domain/` core is pure (no IO), and **workers call the same services as the API** so logic never drifts.

```mermaid
flowchart TB
  API[API routers] --> SVC[services]
  WK[arq workers] --> SVC
  SVC --> REPO[repositories]
  SVC --> DOM[domain core - pure, no IO]
  REPO --> DB[(Postgres + pgvector + pgcrypto)]
  SVC --> OBJ[(S3 object store - ciphertext only)]
  SVC --> GW[LiteLLM proxy - single model egress]
```

**Stack:** FastAPI · SQLAlchemy 2.0 (async) + Alembic · `arq` (Redis) workers · pydantic v2 ·
`instructor` · `uv`. Layered (Clean Architecture): `app/{api,services,repositories,domain,workers,storage,db,...}`.
See the hub's `docs/` for the authoritative spec and `docs/11-roadmap/tasks-backend.md` for the build order.
