.DEFAULT_GOAL := help
PY ?= python

# Load .env (created on first use) so targets see the same model names as the stack.
-include .env
export

.PHONY: help
help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

.env:
	cp .env.example .env

# ---------------------------------------------------------------- stack
.PHONY: up up-llm down logs ps pull-models
up: .env ## Build and start the full stack (API on :8000)
	docker compose up -d --build --wait api

up-llm: .env ## Also start Ollama (large download on first run)
	docker compose --profile llm up -d --build --wait api ollama

down: ## Stop the stack (keeps volumes)
	docker compose --profile llm down

logs: ## Tail API logs
	docker compose logs -f api

ps: ## Show service status
	docker compose ps

pull-models: up-llm ## Download the configured LLM and embedding models into Ollama
	docker compose exec ollama ollama pull $(or $(NEXUS_LLM_MODEL),llama3.1:8b)
	docker compose exec ollama ollama pull $(or $(NEXUS_EMBEDDING_MODEL),nomic-embed-text)

# ---------------------------------------------------------------- dev
.PHONY: install lock dev migrate revision
install: ## Install the package with dev tools and git hooks
	uv sync --extra dev   # or: $(PY) -m pip install -e ".[dev]"
	uv run pre-commit install

lock: ## Re-resolve uv.lock after changing dependencies in pyproject.toml
	uv lock

dev: .env ## Run the API on the host with reload (needs `docker compose up -d postgres redis`)
	uvicorn --factory nexus.main:create_app --reload --port 8000

migrate: ## Apply migrations
	alembic upgrade head

revision: ## New migration: make revision m="add documents"
	alembic revision --autogenerate -m "$(m)"

# ---------------------------------------------------------------- quality
.PHONY: lint fmt typecheck test test-integration check
lint: ## Lint and format-check
	ruff check .
	ruff format --check .

fmt: ## Auto-fix lint and format
	ruff check --fix .
	ruff format .

typecheck: ## mypy --strict
	mypy

test: ## Unit tests
	pytest --cov --cov-report=term-missing

test-integration: ## Tests against real Postgres/Redis (run `make up` first)
	pytest -m integration

check: lint typecheck test ## Everything CI runs, minus Docker
