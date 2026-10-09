#!/usr/bin/env bash
# Off-host semantic compile of NinjaScript AddOn sources against the real
# NinjaTrader reference assemblies, using mono's C# compiler (#2115 v2).
#
# NinjaScript normally compiles only inside NT on nt-windows. This check runs
# the same source through `mcs` referencing NT's own DLLs, so a misspelled NT
# API, a wrong overload, or a C# feature NT cannot compile fails BEFORE the
# closed-market deploy. It does not execute anything.
#
# Reference assemblies are proprietary and are NOT stored in the repo. Fetch
# them read-only from nt-windows into a local directory first:
#   NinjaTrader.Core.dll NinjaTrader.Gui.dll Newtonsoft.Json.dll SharpDX.dll
#   SharpDX.Direct2D1.dll   (C:\Program Files\NinjaTrader 8\bin\)
#   WindowsBase.dll PresentationCore.dll PresentationFramework.dll System.Xaml.dll
#                           (C:\Windows\Microsoft.NET\assembly\GAC_*\...\v4.0_*)
#
# Usage: scripts/nt_addon_compile_check.sh <ref-dir> [source.cs ...]
#   default sources: services/nt-webhook/RalphTickHeartbeatExporter.cs
# Compiler: `mcs` on PATH, else the mono:6.12 docker image.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REF_DIR="${1:?usage: $0 <ref-dir> [source.cs ...]}"
shift || true
SOURCES=("$@")
[[ ${#SOURCES[@]} -gt 0 ]] || SOURCES=("$ROOT/services/nt-webhook/RalphTickHeartbeatExporter.cs")

REF_DIR="$(cd "$REF_DIR" && pwd)"
REFS=(NinjaTrader.Core.dll NinjaTrader.Gui.dll Newtonsoft.Json.dll SharpDX.dll SharpDX.Direct2D1.dll
      WindowsBase.dll PresentationCore.dll PresentationFramework.dll System.Xaml.dll)
for ref in "${REFS[@]}"; do
  [[ -r "$REF_DIR/$ref" ]] || { echo "FAIL: missing reference assembly $REF_DIR/$ref"; exit 1; }
done

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
names=()
for src in "${SOURCES[@]}"; do
  cp "$src" "$WORK/"
  names+=("$(basename "$src")")
done

run_mcs() {
  local refdir="$1" workdir="$2"; shift 2
  local args=(-langversion:7 -target:library -nowarn:618,1591 -out:check.dll -r:System.Net.Http.dll)
  for ref in "${REFS[@]}"; do args+=("-r:$refdir/$ref"); done
  (cd "$workdir" && mcs "${args[@]}" "$@")
}

if command -v mcs >/dev/null 2>&1; then
  run_mcs "$REF_DIR" "$WORK" "${names[@]}"
elif command -v docker >/dev/null 2>&1; then
  ref_args=""
  for ref in "${REFS[@]}"; do ref_args+=" -r:/ref/$ref"; done
  # File names travel as positional arguments ("$@"), never through shell text.
  docker run --rm -v "$REF_DIR:/ref:ro" -v "$WORK:/w" -w /w mono:6.12 \
    bash -c 'mcs -langversion:7 -target:library -nowarn:618,1591 -out:check.dll -r:System.Net.Http.dll '"$ref_args"' -- "$@"' \
    _ "${names[@]}"
else
  echo "FAIL: no mcs and no docker"
  exit 1
fi
echo "COMPILE OK — ${names[*]} against NT reference assemblies in $REF_DIR"
