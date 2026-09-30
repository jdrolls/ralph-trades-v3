#!/usr/bin/env python3
"""Build a commit-pinned NinjaTrader heartbeat maintenance bundle.

Packaging is deliberately separate from deployment: this command only reads
Git objects and writes one new ZIP.  It never installs, uploads, launches, or
invokes a runtime entrypoint.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUNDLE_ROOT = "bundle"
REF_RE = re.compile(r"^[0-9a-f]{40}$")
FILES = (
    "scripts/nt_heartbeat_maintenance.py",
    "scripts/nt_heartbeat_native_read.py",
    "scripts/ninjatrader-console/nt_heartbeat_deploy_windows.py",
    "scripts/ninjatrader-console/run_nt_heartbeat_maintenance.py",
    "scripts/ninjatrader-console/nt_ui_lease.py",
    "scripts/ninjatrader-console/record_computer_use.py",
    "scripts/ninjatrader-console/nt_recovery_drill.py",
    "services/nt-webhook/RalphTickHeartbeatExporter.cs",
)


class PackageError(RuntimeError):
    pass


def _git(*args: str, cwd: Path = ROOT) -> bytes:
    try:
        result = subprocess.run(("git", *args), cwd=cwd, check=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise PackageError("git object unavailable") from exc
    return result.stdout


def _validate_ref(ref: str) -> None:
    if not REF_RE.fullmatch(ref):
        raise PackageError("ref must be exactly 40 lowercase hexadecimal characters")
    resolved = _git("rev-parse", "--verify", f"{ref}^{{commit}}").decode("ascii", "strict").strip()
    if resolved != ref:
        raise PackageError("ref is not an exact commit object")
    try:
        _git("merge-base", "--is-ancestor", ref, "refs/remotes/origin/main")
    except PackageError:
        raise PackageError("ref must already be merged into fetched origin/main") from None


def _assert_clean() -> None:
    status = _git("status", "--porcelain=v1", "--untracked-files=all").decode("utf-8", "replace")
    if status:
        raise PackageError("working tree must be clean")


def _read_commit(ref: str, relative: str) -> bytes:
    if relative not in FILES or ".." in Path(relative).parts or Path(relative).is_absolute():
        raise PackageError("artifact path is outside fixed whitelist")
    return _git("show", "--format=", "--no-ext-diff", f"{ref}:{relative}")


def build(ref: str, output: Path) -> Path:
    _validate_ref(ref)
    _assert_clean()
    if output.exists():
        raise PackageError("output already exists; refusing overwrite")
    if output.name != "ralph-nt-heartbeat-maintenance.zip":
        raise PackageError("output filename must be ralph-nt-heartbeat-maintenance.zip")
    artifacts = {path: _read_commit(ref, path) for path in FILES}
    manifest = {
        "ref": ref,
        "files": {path: hashlib.sha256(artifacts[path]).hexdigest() for path in FILES},
    }
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with output.open("xb") as stream, zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in FILES:
                bundle.writestr(f"{BUNDLE_ROOT}/{path}", artifacts[path])
            bundle.writestr(f"{BUNDLE_ROOT}/manifest.json", payload)
    except FileExistsError as exc:
        raise PackageError("output already exists; refusing overwrite") from exc
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True, help="exact 40-character commit SHA")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = build(args.ref, args.output)
    except PackageError as exc:
        print(f"package failed: {exc}", file=sys.stderr)
        return 2
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
