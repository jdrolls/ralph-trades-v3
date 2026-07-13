#!/usr/bin/env bash
# cloud-env-setup.sh — bootstrap Claude Code cloud environments for Ralph's unit suites.
#
# This script is idempotent. It runs ONCE and snapshots in the Claude Code cloud env; changing
# it invalidates the snapshot. It installs a LOCAL throwaway ralph/ralph Postgres role/database
# only — NO production credentials, no .env reads, no VPS/tailnet access.
#
# The Anthropic-managed sandbox has no Docker or systemd PID 1, so PostgreSQL is installed
# natively and started with service (or pg_ctlcluster when service is unavailable). It then
# creates the engine virtualenv and installs the engine, API, and dashboard dependencies.
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

postgres_is_ready() {
  local rc=0
  sudo -u postgres psql -tAc "SELECT 1" >/dev/null || rc=$?
  return "$rc"
}

if ! command -v psql >/dev/null; then
  rc=0
  sudo apt-get update && sudo apt-get install -y postgresql || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "✗ failed to install PostgreSQL" >&2
    exit 1
  fi
  echo "✓ PostgreSQL installed"
else
  echo "✓ PostgreSQL client already installed"
fi

if postgres_is_ready; then
  echo "✓ PostgreSQL already running"
elif command -v service >/dev/null; then
  rc=0
  sudo service postgresql start || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "✗ failed to start PostgreSQL with service" >&2
    exit 1
  fi
  echo "✓ PostgreSQL started with service"
else
  rc=0
  cluster="$(pg_lsclusters --no-header | awk 'NR == 1 { print $1, $2 }')" || rc=$?
  if [ "$rc" -ne 0 ] || [ -z "$cluster" ]; then
    echo "✗ failed to determine the default PostgreSQL cluster" >&2
    exit 1
  fi
  read -r pg_version pg_cluster <<<"$cluster"
  if [ -z "${pg_version:-}" ] || [ -z "${pg_cluster:-}" ]; then
    echo "✗ default PostgreSQL cluster output was incomplete" >&2
    exit 1
  fi

  rc=0
  sudo pg_ctlcluster "$pg_version" "$pg_cluster" start || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "✗ failed to start PostgreSQL with pg_ctlcluster" >&2
    exit 1
  fi
  echo "✓ PostgreSQL started with pg_ctlcluster"
fi

if postgres_is_ready; then
  echo "✓ PostgreSQL is ready"
else
  echo "✗ PostgreSQL did not become ready" >&2
  exit 1
fi

rc=0
{ sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='ralph'" | grep -q 1 \
  || sudo -u postgres psql -c "CREATE ROLE ralph LOGIN PASSWORD 'ralph';"; } || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "✗ failed to ensure the local ralph role exists" >&2
  exit 1
fi
echo "✓ local ralph role is ready"

rc=0
{ sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='ralph'" | grep -q 1 \
  || sudo -u postgres createdb -O ralph ralph; } || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "✗ failed to ensure the local ralph database exists" >&2
  exit 1
fi
echo "✓ local ralph database is ready"

cd "$REPO_ROOT/engine"
if [ -d .venv ]; then
  echo "✓ engine virtualenv already exists"
else
  rc=0
  python3 -m venv .venv || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "✗ failed to create the engine virtualenv" >&2
    exit 1
  fi
  echo "✓ engine virtualenv created"
fi

if [ -f .venv/bin/activate ]; then
  source .venv/bin/activate
else
  echo "✗ engine virtualenv activation script is missing" >&2
  exit 1
fi

rc=0
pip install -e ".[dev]" || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "✗ failed to install engine dependencies" >&2
  exit 1
fi
echo "✓ engine dependencies installed"

if ! command -v bun >/dev/null; then
  rc=0
  curl -fsSL https://bun.sh/install | bash || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "✗ failed to install bun" >&2
    exit 1
  fi
  export PATH="$HOME/.bun/bin:$PATH"
  if command -v bun >/dev/null; then
    echo "✓ bun installed"
  else
    echo "✗ bun installer completed but bun is not on PATH" >&2
    exit 1
  fi
else
  echo "✓ bun already installed"
fi

cd "$REPO_ROOT/api"
rc=0
bun install --frozen-lockfile || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "✗ failed to install API dependencies" >&2
  exit 1
fi
echo "✓ API dependencies installed"

cd "$REPO_ROOT/dashboard"
rc=0
bun install --frozen-lockfile || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "✗ failed to install dashboard dependencies" >&2
  exit 1
fi
echo "✓ dashboard dependencies installed"

echo
echo "Claude Code cloud environment summary"
for version_command in python3 bun psql; do
  rc=0
  "$version_command" --version || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "✗ failed to report $version_command version" >&2
    exit 1
  fi
done
echo "SETUP OK"
