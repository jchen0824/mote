.PHONY: check check-integration check-hud check-formal format docs-architecture

# Integration tests mostly wait for sandbox containers to stop, so run them side by side.
INTEGRATION_WORKERS ?= 6

check:
	uv run --locked ruff check .
	uv run --locked ruff format --check .
	uv run --locked mypy
	uv run --locked python scripts/check_conventions.py
	uv run --locked pytest -m 'not integration and not hud' --fail-on-skip --junitxml=test-results/unit.xml
	uv build

check-integration:
	@test -n "$$TEST_DATABASE_URL" || (echo 'Set TEST_DATABASE_URL to a PostgreSQL /postgres maintenance URL'; exit 1)
	uv run --locked python scripts/check_migrations.py
	rm -rf test-results/step-logs
	RUN_SANDBOX_TESTS=1 uv run --locked pytest -m integration -n $(INTEGRATION_WORKERS) --fail-on-skip --junitxml=test-results/integration.xml
	uv run --locked python formal/approval-flow/check_traces.py test-results/step-logs

check-hud:
	uv run --locked --extra eval mypy
	HUD_TELEMETRY_ENABLED=0 HUD_CLI_ANALYTICS_ENABLED=0 uv run --locked --extra eval pytest -m hud --fail-on-skip --junitxml=test-results/hud.xml

check-formal:
	uv run --locked python formal/approval-flow/check.py --ci
	uv run --locked python formal/approval-flow/check_traces.py

format:
	uv run --locked ruff check --fix .
	uv run --locked ruff format .

docs-architecture:
	@test -n "$$TEST_DATABASE_URL" || (echo 'Set TEST_DATABASE_URL to a PostgreSQL /postgres maintenance URL'; exit 1)
	uv run --locked pytest tests/test_architecture_docs.py --fail-on-skip --update-architecture
