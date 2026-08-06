#!/bin/bash
# contract-preflight-wrapper.sh — run #1455 from the engine virtualenv.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate
exec python3 -u "$SCRIPT_DIR/contract_preflight.py" "$@"
