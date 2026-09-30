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
PORT_BINDING="$(docker port "$CONTAINER" 5432/tcp | head -n 1)"
PORT="${PORT_BINDING##*:}"
[[ "$PORT_BINDING" == "127.0.0.1:${PORT}" && "$PORT" =~ ^[0-9]+$ ]] || {
  echo "FAIL: isolated PostgreSQL port is not an exact loopback binding: ${PORT_BINDING}" >&2
  exit 1
}
# Prove the target identity through the pinned container before the TypeScript
# fixture drops public. Docker's exact loopback binding above belongs only to
# this named disposable container; no shared DATABASE_URL is consulted.
IDENTITY="$(docker exec -e PGPASSWORD=t "$CONTAINER" psql -h 127.0.0.1 -U postgres -d ralph -Atq -c "SELECT current_database() || '|' || inet_server_port()::text")"
[[ "$IDENTITY" == "ralph|5432" ]] || {
  echo "FAIL: unexpected isolated PostgreSQL identity: ${IDENTITY}" >&2
  exit 1
}
echo "isolated fixture database: ${IDENTITY}; host loopback port: ${PORT} (${CONTAINER})"

cd "$ROOT/api"
DATABASE_URL="postgres://postgres:t@127.0.0.1:${PORT}/ralph" bun src/lib/fast-activation.integration.ts
