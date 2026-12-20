#!/bin/sh
# Run a backend command inside the container. When a package proxy is
# configured (UV_DEFAULT_INDEX), the dev entrypoint has already synced the
# environment from a temporary proxy lock, so skip syncing to avoid rewriting
# the bind-mounted uv.lock.
set -eu

if [ -n "${UV_DEFAULT_INDEX:-}" ]; then
  exec uv run --no-sync "$@"
fi

exec uv run "$@"
