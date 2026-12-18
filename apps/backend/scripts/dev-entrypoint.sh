#!/bin/sh
set -eu

if [ -n "${UV_DEFAULT_INDEX:-}" ]; then
  mkdir -p /tmp/pantrypilot-uv-project
  cp /app/pyproject.toml /app/uv.lock /app/README.md /tmp/pantrypilot-uv-project/
  UV_PROJECT_ENVIRONMENT=/app/.venv uv lock --project /tmp/pantrypilot-uv-project
  UV_PROJECT_ENVIRONMENT=/app/.venv uv sync --locked --no-install-project --group dev --project /tmp/pantrypilot-uv-project
  exec uv run --no-sync fastapi dev src/main.py --host 0.0.0.0 --port 8000
fi

exec uv run fastapi dev src/main.py --host 0.0.0.0 --port 8000
