.PHONY: help install test lint type format check coverage sim serve docker e2e clean

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%-12s %s\n", $$1, $$2}'

install:  ## Install the package with dev dependencies
	python -m pip install -e ".[dev]"

test:  ## Run the test suite
	python -m pytest -q

coverage:  ## Run tests with a coverage report
	python -m pytest -q --cov=content_server_mcp --cov-report=term-missing

lint:  ## Lint with ruff
	ruff check .

format:  ## Format with ruff
	ruff format .

type:  ## Type-check with mypy
	mypy

check: lint type test  ## Everything CI runs

sim:  ## Run the built-in Content Server simulator on :8080
	python -m content_server_mcp.simulator --port 8080

serve:  ## Run the MCP server over stdio
	python -m content_server_mcp.cli serve

e2e:  ## Sync and check health against a local simulator
	python -m content_server_mcp.simulator --port 8080 & \
	SIM_PID=$$!; sleep 1; \
	CSM_BASE_URL=http://127.0.0.1:8080/otcs/cs.exe CSM_USERNAME=admin \
	CSM_PASSWORD=sim-password CSM_DB_PATH=/tmp/e2e.db CSM_SYNC_ROOTS=2000 \
	python -m content_server_mcp.cli sync --mode full; \
	CSM_BASE_URL=http://127.0.0.1:8080/otcs/cs.exe CSM_USERNAME=admin \
	CSM_PASSWORD=sim-password CSM_DB_PATH=/tmp/e2e.db CSM_SYNC_ROOTS=2000 \
	python -m content_server_mcp.cli health; \
	kill $$SIM_PID

docker:  ## Build the image
	docker build -t content-server-mcp:dev .

clean:  ## Remove build and test artefacts
	rm -rf .pytest_cache .mypy_cache .ruff_cache build dist *.egg-info .coverage htmlcov
