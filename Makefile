# Glasshouse backend — developer entrypoints. `make help` lists them.
.DEFAULT_GOAL := help
COMPOSE := docker compose

.PHONY: help sync hooks dev up down logs test migrate openapi lint fmt typecheck check gateway-key local-user

help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-11s\033[0m %s\n", $$1, $$2}'

sync: ## Install/refresh dependencies (uv)
	uv sync

hooks: ## Install the pre-commit git hooks
	uv run pre-commit install --install-hooks
	uv run pre-commit install --hook-type pre-push

dev: ## Bring up the local stack (Postgres + Redis + SeaweedFS + hot-reload API)
	$(COMPOSE) up --build

up: ## Start the backing services in the background (db + redis + seaweedfs)
	$(COMPOSE) up -d db redis seaweedfs

down: ## Stop the stack
	$(COMPOSE) down

logs: ## Tail the stack logs
	$(COMPOSE) logs -f

test: ## Run the test suite (spins real Postgres + SeaweedFS via testcontainers)
	uv run pytest

migrate: ## Apply database migrations (available from M0.4)
	uv run alembic upgrade head

openapi: ## Export the OpenAPI schema to openapi.json (the published contract)
	uv run python -m scripts.export_openapi

lint: ## Lint + format check
	uv run ruff check .
	uv run ruff format --check .

fmt: ## Auto-format and apply safe lint fixes
	uv run ruff format .
	uv run ruff check --fix .

typecheck: ## Static type check (mypy --strict)
	uv run mypy .

check: lint typecheck ## All static checks (CI mirror)

gateway-key: ## Issue the app's key for the paid Claude proxy, once (budget: 60 USD)
	$(COMPOSE) --profile claude exec litellm-claude python /app/issue_key.py

local-user: ## Create (or show) the user for trying the app locally without Clerk
	@$(COMPOSE) exec -T db psql -U glasshouse -d glasshouse -qtA -v ON_ERROR_STOP=1 -c "INSERT INTO users (clerk_user_id) VALUES ('local') ON CONFLICT (clerk_user_id) DO UPDATE SET clerk_user_id = EXCLUDED.clerk_user_id RETURNING 'DEV_USER_ID=' || id"
