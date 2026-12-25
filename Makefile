UV ?= uv
UV_RUN ?= $(UV) run --locked

.PHONY: setup setup-hooks lock lock-check test lint spell fmt fmt-check typecheck module-report coverage build smoke ci check clean

setup: setup-hooks
	$(UV) sync

setup-hooks:
	$(UV) run pre-commit install --install-hooks --hook-type pre-commit --hook-type pre-push

lock:
	$(UV) lock

lock-check:
	$(UV) lock --check

test:
	$(UV) run pytest -q -p no:rerunfailures -m "not network"

lint:
	$(UV_RUN) ruff check src tests scripts
	$(UV_RUN) lint-imports

spell:
	@git ls-files -z | xargs -0 $(UV_RUN) codespell

fmt:
	$(UV) run ruff format src tests scripts

fmt-check:
	$(UV_RUN) ruff format --check src tests scripts

typecheck:
	$(UV_RUN) ty check

module-report:
	$(UV_RUN) python scripts/report_module_changes.py

coverage:
	$(UV_RUN) coverage erase
	PYTHONHASHSEED=0 $(UV_RUN) coverage run -m pytest -q -p no:rerunfailures -m "not network"
	$(UV_RUN) coverage report

build:
	rm -rf dist
	$(UV) build

smoke: build
	@whl=$$(ls dist/*.whl); \
	$(UV) run --isolated --no-project --with "$$whl" chat_downloader --version && \
	$(UV) run --isolated --no-project --with "$$whl" python -I scripts/check_installed_wheel.py && \
	$(UV) run --isolated --no-project --with "$$whl" python -I scripts/check_installed_mcp.py base && \
	$(UV) run --isolated --no-project --with "$$whl[mcp]" python -I scripts/check_installed_mcp.py mcp

ci: lock-check lint spell fmt-check typecheck coverage smoke

check: lint spell fmt-check typecheck test

clean:
	find . -type d -name '__pycache__' -exec rm -rf {} +
	rm -rf .import_linter_cache .pytest_cache .ruff_cache .coverage build htmlcov \
		dist src/chat_downloader.egg-info *.egg-info
