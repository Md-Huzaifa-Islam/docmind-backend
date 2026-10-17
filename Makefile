# Local workflow. Python tooling runs through uv; services run in Docker.
UV ?= uv
DC ?= docker compose

.PHONY: install up down logs lint typecheck test check seed eval migrate fmt

install:
	$(UV) sync

up:
	$(DC) up -d --build --wait

down:
	$(DC) down

logs:
	$(DC) logs -f api worker

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .

fmt:
	-$(UV) run ruff check --fix .
	$(UV) run ruff format .

typecheck:
	$(UV) run mypy docmind

test:
	$(UV) run pytest

check: lint typecheck test

migrate:
	$(DC) exec api alembic upgrade head

# Writes the Northwind docs to seed-docs/, ingests them, builds the eval set, runs evals
# and creates historical conversations. Runs inside the api container.
seed:
	$(DC) exec api python -m docmind.seed

# Runs the default eval set against the demo KB and writes docs/eval-report.md.
eval:
	$(DC) exec api python -m docmind.eval run --kb demo --set default --out /tmp/eval-report.md
	$(DC) cp api:/tmp/eval-report.md docs/eval-report.md
