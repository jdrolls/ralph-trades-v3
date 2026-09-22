#!/usr/bin/env bash
# Isolated PostgreSQL integration coverage for the #1986 fast-activation path.
# It is intentionally Docker-gated: no host/live database is ever contacted.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="fast-activation-1986-test-$$"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo 'SKIP: docker unavailable — #1986 fast-activation isolated PostgreSQL integration not run.'
  exit 0
fi

[[ -f "$ROOT/api/src/lib/fast-activation.integration.ts" ]] || { echo 'FAIL: integration runner missing' >&2; exit 1; }
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=t -e POSTGRES_USER=postgres -e POSTGRES_DB=ralph -p 127.0.0.1::5432 postgres:16 >/dev/null
for _ in $(seq 1 60); do
  docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres -d ralph >/dev/null 2>&1 || { echo 'FAIL: isolated PostgreSQL never became ready' >&2; exit 1; }
PORT="$(docker port "$CONTAINER" 5432/tcp | awk -F: 'NR==1 {print $NF}')"
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo 'FAIL: could not determine isolated PostgreSQL port' >&2; exit 1; }

cd "$ROOT/api"
DATABASE_URL="postgres://postgres:t@127.0.0.1:${PORT}/ralph" bun src/lib/fast-activation.integration.ts
