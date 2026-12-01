.PHONY: clean build smoke-package publish publish-test install dev test lint format format-check typecheck check relock-scripts verify-oldest-versions test-docker test-docker-x86_64 test-docker-aarch64

clean:
	rm -rf dist/ build/ *.egg-info src/*.egg-info
	find src tests -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find src tests -type f -name "*.pyc" -delete

build: clean
	uv build

# Install the built wheel with the newest releases of its declared dependencies and run it
smoke-package: clean build
	uvx --isolated --refresh --from dist/*.whl python -I tests/smoke_package.py

publish: smoke-package
	@set -a && . ./.env && set +a && uv publish

publish-test: smoke-package
	@set -a && . ./.env && set +a && \
		UV_PUBLISH_TOKEN="$$UV_PUBLISH_TOKEN_TESTPYPI" uv publish \
		--publish-url https://test.pypi.org/legacy/

install:
	uv pip install -e .

dev:
	uv sync --dev

test:
	uv run pytest

lint:
	uv run ruff check src/

format:
	uv run ruff format src/

format-check:
	uv run ruff format --check src/

typecheck:
	uv run mypy src/

check: lint format-check typecheck test

relock-scripts:
	uv run python -m tests.relock_script_versions

# Install releases into throwaway roots to record the oldest each recipe handles; see tests/verify_oldest_versions.py
verify-oldest-versions:
	uv run python -m tests.verify_oldest_versions

# pytest plus a live install of the catalog in an Ubuntu container per architecture; see docker/Dockerfile
test-docker: test-docker-x86_64 test-docker-aarch64

test-docker-x86_64:
	docker/test.sh x86_64

test-docker-aarch64:
	docker/test.sh aarch64
