#!/usr/bin/env bash
# Fetch Dify's own compose stack, pinned. Dify ships ~10 services (api, worker,
# web, db, redis, sandbox, ssrf proxy, nginx, vector store) — vendoring a
# trimmed copy would drift, so we clone the tag and layer our env on top.
set -euo pipefail

DIFY_TAG="1.16.1"
HERE="$(cd "$(dirname "$0")" && pwd)"
UPSTREAM="$HERE/upstream"

if [ ! -d "$UPSTREAM" ]; then
  echo "Cloning dify @$DIFY_TAG into $UPSTREAM ..."
  git clone --depth 1 --branch "$DIFY_TAG" https://github.com/langgenius/dify.git "$UPSTREAM"
fi

if [ ! -f "$UPSTREAM/docker/.env" ]; then
  cp "$UPSTREAM/docker/.env.example" "$UPSTREAM/docker/.env"
  if [ -f "$HERE/dify.env.example" ]; then
    echo "" >> "$UPSTREAM/docker/.env"
    echo "# --- adk-comparison overrides (from platforms/dify/dify.env.example) ---" >> "$UPSTREAM/docker/.env"
    grep -v '^\s*#' "$HERE/dify.env.example" | grep -v '^\s*$' >> "$UPSTREAM/docker/.env" || true
  fi
  echo "Wrote $UPSTREAM/docker/.env (with adk-comparison overrides)."
fi

echo "Dify stack ready: docker compose -f $UPSTREAM/docker/docker-compose.yaml up -d"
