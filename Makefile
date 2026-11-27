.PHONY: check check-container
check:
	uv sync --locked
	uv run --locked ruff check .
	uv run --locked ruff format --check .
	uv run --locked pytest -q
	uv build
	uv run --locked python tests/check_install.py
	git diff --check
	@if [ -f publish/config.toml ] && command -v publish-public >/dev/null 2>&1; then publish-public --check-head .; fi

check-container:
	bash scripts/check-container.sh
