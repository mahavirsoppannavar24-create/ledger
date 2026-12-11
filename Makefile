# Developer entry points. Every target runs inside the project-local virtual environment
# managed by uv; nothing is installed globally.

UV ?= uv
PYTEST_WORKERS ?= 4
LEDGER_TEST_PG_ADMIN_DSN ?= postgresql://postgres@127.0.0.1:5432/postgres
export LEDGER_TEST_PG_ADMIN_DSN

.PHONY: sync lint format typecheck test test-fast test-pg check build clean

sync:
	$(UV) sync --frozen

lint:
	$(UV) run --frozen ruff check src tests
	$(UV) run --frozen ruff format --check src tests

format:
	$(UV) run --frozen ruff format src tests
	$(UV) run --frozen ruff check --fix src tests

typecheck:
	$(UV) run --frozen mypy

# Full suite, PostgreSQL tests included (they create and drop ledger_test_* databases).
test:
	$(UV) run --frozen pytest -n $(PYTEST_WORKERS)

# Everything that needs no database.
test-fast:
	$(UV) run --frozen pytest -n $(PYTEST_WORKERS) -m "not postgres and not slow"

test-pg:
	$(UV) run --frozen pytest -n $(PYTEST_WORKERS) -m postgres

check: lint typecheck test

build:
	$(UV) build

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .hypothesis dist build
