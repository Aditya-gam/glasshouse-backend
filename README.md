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
### Models
Every model call goes through a LiteLLM proxy on `127.0.0.1:4000`. Two compose profiles, one at a time:

| | `gateway` (default) | `claude` |
|---|---|---|
| Models | Ollama, on this machine | Claude, over the API |
| Cost | free | paid, at most 60 USD in total |
| Start | `docker compose --profile gateway up` | see below |

To use Claude:
1. `cp gateway/.env.example gateway/.env` and fill in its three values. The Anthropic key goes there,
   as `ANTHROPIC_API_KEY`, and nowhere else: only the proxy's container reads that file, and the app
   refuses to start if it can read a provider key.
2. `docker compose --profile claude up -d litellm-claude`, then `make gateway-key`. It prints the app's
   own key once, with the budget on it.
3. In the app's `.env`, set `LITELLM_VIRTUAL_KEY` to that key and `GATEWAY_PROFILE=claude`.
4. `uv run python -m scripts.gateway_smoke --spend-real-money` makes one call per slot on made-up text,
   prints model, tokens and cost, and stops at 0.50 USD (`--max-usd`).

When the budget is spent, every call fails with HTTP 422. A failed call shows only the slot and the
HTTP status, in the app and in the proxy: the provider's error text can quote the user, so neither
logs it. `app/gateway/slots.py` says which model fills which slot.

### Try it on your own export
Everything runs on this machine; only the model calls leave it. No Clerk account is needed: the
frontend sends the id of a local user, which the API accepts only while `ENVIRONMENT` is `local`,
`dev` or `test`.

```bash
docker compose --profile claude up -d --build   # after steps 1 to 4 above; `gateway` for local models
make migrate                                    # creates the tables; again after every pull
make local-user                                 # prints DEV_USER_ID=...
```

Then, in the frontend repo, with the id from above:

```bash
DEV_USER_ID=... pnpm dev:local                  # http://localhost:3000
```

The first import takes longer, because the worker downloads its embedding model. After that, 5,000
comments took about 70 seconds on an M2 Pro. Findings say "Reliability not measured" until
`scripts.seed_synthpai` and `scripts.run_eval` have run. `docker compose --profile claude down -v` deletes everything, the
gateway's record of what was spent included.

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
`uv`. Layered (Clean Architecture): `app/{api,services,repositories,domain,workers,storage,db,...}`.
See the hub's `docs/` for the authoritative spec and `docs/11-roadmap/tasks-backend.md` for the build order.
