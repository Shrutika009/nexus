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
.PHONY: up up-obs loadtest down logs ps pull-models org user bench
up: .env ## Build and start the stack: web UI on :8080, API on :8000, worker, Postgres, Redis, storage, Ollama
	docker compose up -d --build --wait api worker web

up-obs: .env ## `make up` plus Prometheus (:9090), Grafana (:3000) and Jaeger (:16686), with tracing on
	NEXUS_OTEL_ENDPOINT=http://jaeger:4318 docker compose --profile observability up -d --build --wait api worker web prometheus grafana jaeger

loadtest: ## Load test search through nginx and write docs/benchmarks/load-test.md (stack up, `make eval` done)
	$(PY) scripts/loadtest.py $(if $(answers),--answers $(answers),)

down: ## Stop the stack (keeps volumes)
	docker compose down

logs: ## Tail API and worker logs
	docker compose logs -f api worker

ps: ## Show service status
	docker compose ps

pull-models: ## Download the LLM (large; needed from Phase 3). The embedding model is pulled by `make up`.
	docker compose exec ollama ollama pull $(or $(NEXUS_LLM_MODEL),llama3.1:8b)

org: ## Create an organization: make org name="Acme" [admin=ada@acme.example]
	docker compose exec api nexus-admin org create "$(name)" \
	  $(if $(admin),--admin-email "$(admin)",)

user: ## Add a user: make user org=<org-id> email=a@b.c [role=admin|member|viewer]
	docker compose exec api nexus-admin user create "$(org)" "$(email)" \
	  $(if $(role),--role "$(role)",)

bench: ## Ingestion benchmark: make bench org=<org-id> [corpus=.corpus]
	python scripts/make_corpus.py --out $(or $(corpus),.corpus)
	python scripts/bench_ingest.py --corpus $(or $(corpus),.corpus) --org $(org)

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
.PHONY: eval eval-baseline eval-gen eval-gen-baseline
eval: ## Retrieval eval on the golden set (real embeddings; needs the stack up)
	nexus-eval --check

eval-baseline: ## Accept the current eval numbers as the CI baseline (commit eval/baseline.json)
	nexus-eval --write-baseline

eval-gen: ## Generation eval: faithfulness, citations, abstention (needs `make pull-models`)
	nexus-eval-gen $(if $(limit),--limit $(limit),)

eval-gen-baseline: ## Accept the current generation numbers as the baseline
	nexus-eval-gen --write-baseline

.PHONY: web-install web-dev web-check web-e2e
web-install: ## Install the web UI's dependencies (Node 20.19+)
	cd frontend && npm ci

web-dev: ## Run the web UI with hot reload on :5173, proxying /v1 to the API on :8000
	cd frontend && npm run dev

web-check: ## Web UI: lint, format check, type-check, unit tests, build
	cd frontend && npm run lint && npm run format:check && npm run typecheck && npm test && npm run build

web-e2e: ## Web UI end-to-end test against the running stack (make up first)
	cd frontend && npm run e2e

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
	alembic upgrade head   # RLS policies and the nexus_app role live in migration 0004
	pytest -m integration

check: lint typecheck test ## Everything CI runs, minus Docker
