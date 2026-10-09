#!/usr/bin/env python3
"""nt_addon_parity.py — NinjaScript deploy-drift detector for nt-windows (#1534).

`services/nt-webhook/*.cs` was the only production surface in the repo with no
deploy-parity coverage at all. `scripts/check-deploy-parity.sh` hashes a
canonical file set across the Mac, ralph-live and ralph-discovery; nt-windows is
not a participant, so a NinjaScript file sat three merged commits stale for three
months (#1360) while every green signal stayed green.

The addon's own drift signal — the `ADDON_VERSION` constant — failed in both
directions at once. It is written with `NinjaTrader.Code.Output.Process(...)`,
which paints a GUI tab and nothing on disk, so no cron, script or ssh session can
read it; and a hand-patch does not bump it, so on 2026-08-07 it actively asserted
a *false* state (`v2026-05-13-issue220` on a file that had been edited that day).

This is the drift detector in the shape `check-deploy-parity.sh` established:
READ-ONLY, alert-only, no auto-deploy. A NinjaTrader recompile needs an NT
restart and therefore a market-closed window and a human (#1360), so the
remediation stays manual by design.

What it compares
----------------
Deployed  : every `*.cs` under `%USERPROFILE%\\Documents\\NinjaTrader 8\\bin\\Custom\\AddOns`
            on nt-windows, fetched over ssh as base64 (never mutated).
Repository: every `*.cs` under `services/nt-webhook/` at `origin/main`.

Content is normalized before hashing — UTF-8 BOM stripped, CRLF/CR folded to LF,
trailing whitespace at EOF dropped. Those three are transport artifacts of
copying a file onto a Windows box (the deployed `RalphFillsExporter.cs` carries a
BOM the repo copy does not); a detector that fires forever on them is a detector
nobody reads.

Finding kinds
-------------
content_drift        deployed content differs from the repo ref.
version_false_parity deployed content differs BUT the deployed `ADDON_VERSION`
                     is byte-identical to the repo's — the hand-patch signature.
                     Reported as its own finding so a stale version string reads
                     as a second, distinct failure rather than being folded into
                     the first (issue #1534 acceptance criterion 2).
version_unreadable   reported ALONGSIDE a content_drift when the deployed file
                     carries no `ADDON_VERSION` constant, so the drifted file
                     cannot even name what it claims to be. Deliberately not
                     raised on its own: a file that matches `origin/main` byte
                     for byte is in parity by definition, and a missing constant
                     there is a property of the merged source, not drift on the
                     box. Flagging it would make this detector fire on a
                     correctly-deployed file, which is how detectors get muted.
missing_on_box       tracked in the repo, absent from the AddOns directory.
                     Files in UNDEPLOYED_BY_DESIGN are exempt from this kind
                     ONLY — if one does appear on the box, it is compared
                     like any other tracked addon and its drift still reports.
untracked_on_box     present on the box, tracked nowhere in the repo.

Every finding line carries the deployed `ADDON_VERSION`, per the same criterion.

Exit codes
----------
0  parity — every tracked addon matches the ref, no untracked strays.
1  drift  — at least one finding. The wrapper turns this into a WARNING alert.
2  operational failure — ssh unreachable, git ref unresolvable, empty fetch.
   Never silent: an unreachable box means the check did not run, which the
   wrapper escalates rather than swallowing.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

DEFAULT_NT_HOST = "nt-windows"
DEFAULT_REF = "origin/main"
DEFAULT_REPO_SUBDIR = "services/nt-webhook"
DEFAULT_ADDON_DIR = r"Documents\NinjaTrader 8\bin\Custom\AddOns"

# Repo-tracked AddOns that are intentionally NOT deployed to nt-windows. Their
# absence from the box is the designed state, so it is not `missing_on_box`
# (#2156 item 6). Presence is still checked: a copy that does land on the box is
# compared against the repo and any drift reports normally.
UNDEPLOYED_BY_DESIGN = frozenset({
    # #1617 review candidate; its header says it is "not NinjaScript-compiled,
    # loaded, or deployed". Remove from this set when it is deployed.
    "RalphCopierNativeObserver.cs",
})

# Matches `private const string ADDON_VERSION = "v2026-08-08-issue1500";`
VERSION_RE = re.compile(rb'ADDON_VERSION\s*=\s*"([^"]*)"')

# PowerShell emits `#< CLIXML` plus an `<Objs ...>` progress blob on some remote
# invocations; neither is part of the payload.
NOISE_PREFIXES = ("#< CLIXML", "<Objs")

SSH_OPTS = (
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=2",
    "-o", "BatchMode=yes",
)


@dataclass
class Finding:
    """One drift fact about one file. `deployed_version` is always populated."""

    file: str
    kind: str
    deployed_version: str
    repo_version: str
    deployed_sha: str
    repo_sha: str
    detail: str


def normalize(data: bytes) -> bytes:
    """Strip transport artifacts so only real content differences survive."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return data.rstrip()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_version(data: bytes) -> str:
    match = VERSION_RE.search(data)
    if not match:
        return "absent"
    return match.group(1).decode("utf-8", "replace")


def powershell_payload(addon_dir: str) -> str:
    """Build the remote reader. Content comes back base64 so no quoting, encoding
    or line-ending decision is taken on the Windows side."""
    quoted = addon_dir.replace("'", "''")
    return (
        f"$dir = Join-Path $env:USERPROFILE '{quoted}'\n"
        "if (-not (Test-Path -LiteralPath $dir)) { Write-Output 'NODIR'; exit 0 }\n"
        "Get-ChildItem -LiteralPath $dir -Filter *.cs | ForEach-Object {\n"
        "  Write-Output ('BEGIN|' + $_.Name)\n"
        "  Write-Output ([Convert]::ToBase64String([IO.File]::ReadAllBytes($_.FullName)))\n"
        "  Write-Output 'END'\n"
        "}\n"
    )


def parse_deployed_stream(stream: str) -> dict[str, bytes]:
    """Parse BEGIN|name / base64 / END frames, ignoring PowerShell noise."""
    files: dict[str, bytes] = {}
    current: Optional[str] = None
    buffer: list[str] = []
    for raw_line in stream.splitlines():
        line = raw_line.strip("\r\n \t")
        if not line or line.startswith(NOISE_PREFIXES):
            continue
        if line.startswith("BEGIN|"):
            current = line.split("|", 1)[1]
            buffer = []
        elif line == "END":
            if current is None:
                raise RuntimeError("malformed remote output: END without BEGIN")
            try:
                files[current] = base64.b64decode("".join(buffer), validate=True)
            except (ValueError, TypeError) as exc:
                raise RuntimeError(f"undecodable base64 payload for {current}: {exc}") from exc
            current = None
        elif current is not None:
            buffer.append(line)
    if current is not None:
        raise RuntimeError(f"malformed remote output: unterminated frame for {current}")
    return files


def fetch_deployed_ssh(host: str, addon_dir: str, ssh_bin: str, timeout: int) -> dict[str, bytes]:
    """Read the deployed addon sources over ssh. READ-ONLY on the remote side."""
    encoded = base64.b64encode(powershell_payload(addon_dir).encode("utf-16le")).decode()
    command = [
        ssh_bin, *SSH_OPTS, host,
        "powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded,
    ]
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ssh fetch from {host} timed out after {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip().splitlines()
        tail = stderr[-1] if stderr else f"exit {exc.returncode}"
        raise RuntimeError(f"ssh fetch from {host} failed: {tail}") from exc
    except OSError as exc:
        raise RuntimeError(f"ssh fetch from {host} failed: {exc}") from exc

    if "NODIR" in result.stdout:
        raise RuntimeError(f"AddOns directory not found on {host}: %USERPROFILE%\\{addon_dir}")
    files = parse_deployed_stream(result.stdout)
    if not files:
        # An empty AddOns directory is indistinguishable from a silently broken
        # reader, and either one means the check did not run. Fail loud.
        raise RuntimeError(f"ssh fetch from {host} returned no .cs files")
    return files


def fetch_deployed_dir(path: Path) -> dict[str, bytes]:
    """Read a local directory as if it were the box — the synthetic-state seam
    the acceptance criteria's in-parity run and the stub harness both use."""
    if not path.is_dir():
        raise RuntimeError(f"--deployed-dir is not a directory: {path}")
    files = {p.name: p.read_bytes() for p in sorted(path.glob("*.cs"))}
    if not files:
        raise RuntimeError(f"--deployed-dir contains no .cs files: {path}")
    return files


def fetch_repo(repo_dir: Path, ref: str, subdir: str) -> dict[str, bytes]:
    """Read the tracked addon sources at `ref` (never the working tree — the
    box is supposed to match what was merged, not what is checked out)."""
    try:
        listing = subprocess.run(
            ["git", "-C", str(repo_dir), "ls-tree", "--name-only", f"{ref}:{subdir}"],
            check=True, text=True, capture_output=True, timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"cannot list {subdir} at {ref} in {repo_dir}: {exc}") from exc

    names = [line.strip() for line in listing.splitlines() if line.strip().endswith(".cs")]
    if not names:
        raise RuntimeError(f"no .cs files tracked under {subdir} at {ref}")

    files: dict[str, bytes] = {}
    for name in names:
        try:
            files[name] = subprocess.run(
                ["git", "-C", str(repo_dir), "show", f"{ref}:{subdir}/{name}"],
                check=True, capture_output=True, timeout=60,
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"cannot read {subdir}/{name} at {ref}: {exc}") from exc
    return files


def evaluate(repo: dict[str, bytes], deployed: dict[str, bytes], ignore_untracked: bool) -> list[Finding]:
    findings: list[Finding] = []

    for name in sorted(repo):
        repo_raw = repo[name]
        repo_norm = normalize(repo_raw)
        repo_version = extract_version(repo_raw)

        if name not in deployed:
            if name in UNDEPLOYED_BY_DESIGN:
                continue
            findings.append(Finding(
                file=name, kind="missing_on_box",
                deployed_version="absent", repo_version=repo_version,
                deployed_sha="absent", repo_sha=sha(repo_norm)[:16],
                detail="tracked in the repo but not present in the AddOns directory",
            ))
            continue

        dep_raw = deployed[name]
        dep_norm = normalize(dep_raw)
        dep_version = extract_version(dep_raw)

        if dep_norm == repo_norm:
            continue

        findings.append(Finding(
            file=name, kind="content_drift",
            deployed_version=dep_version, repo_version=repo_version,
            deployed_sha=sha(dep_norm)[:16], repo_sha=sha(repo_norm)[:16],
            detail="deployed source differs from the merged source; NT recompile needed",
        ))

        # The hand-patch signature: the content moved, the version string did
        # not. Distinct failure — the signal is not merely unread, it is lying.
        if dep_version == repo_version and dep_version != "absent":
            findings.append(Finding(
                file=name, kind="version_false_parity",
                deployed_version=dep_version, repo_version=repo_version,
                deployed_sha=sha(dep_norm)[:16], repo_sha=sha(repo_norm)[:16],
                detail="content drifted while ADDON_VERSION stayed identical — the version string asserts a false state",
            ))
        if dep_version == "absent":
            findings.append(Finding(
                file=name, kind="version_unreadable",
                deployed_version="absent", repo_version=repo_version,
                deployed_sha=sha(dep_norm)[:16], repo_sha=sha(repo_norm)[:16],
                detail="deployed file carries no ADDON_VERSION constant",
            ))

    if not ignore_untracked:
        for name in sorted(set(deployed) - set(repo)):
            dep_raw = deployed[name]
            findings.append(Finding(
                file=name, kind="untracked_on_box",
                deployed_version=extract_version(dep_raw), repo_version="absent",
                deployed_sha=sha(normalize(dep_raw))[:16], repo_sha="absent",
                detail="addon present on the box is tracked nowhere in the repo",
            ))

    return findings


def format_finding(finding: Finding) -> str:
    return (
        f"DRIFT: {finding.file} kind={finding.kind} "
        f"deployed_version={finding.deployed_version} repo_version={finding.repo_version} "
        f"deployed_sha={finding.deployed_sha} repo_sha={finding.repo_sha} "
        f"detail={finding.detail}"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare deployed nt-windows NinjaScript sources against the repo ref (#1534).",
        epilog="Exit codes: 0=parity; 1=drift detected; 2=operational failure (box unreachable, ref unresolvable).",
    )
    parser.add_argument("--nt-host", default=DEFAULT_NT_HOST, help="ssh host for the NinjaTrader box")
    parser.add_argument("--addon-dir", default=DEFAULT_ADDON_DIR,
                        help=r"AddOns directory relative to %%USERPROFILE%% on the box")
    parser.add_argument("--deployed-dir", type=Path,
                        help="read the deployed state from a local directory instead of ssh (synthetic/test seam)")
    parser.add_argument("--repo-dir", type=Path, default=REPO_ROOT, help="repo checkout to read the ref from")
    parser.add_argument("--ref", default=DEFAULT_REF, help="git ref the box is expected to match")
    parser.add_argument("--repo-subdir", default=DEFAULT_REPO_SUBDIR, help="tracked NinjaScript source directory")
    parser.add_argument("--ssh-bin", default="ssh", help="ssh binary (stub seam)")
    parser.add_argument("--ssh-timeout", type=int, default=90, help="seconds before the ssh fetch is abandoned")
    parser.add_argument("--ignore-untracked", action="store_true",
                        help="do not report AddOns files that are tracked nowhere in the repo")
    parser.add_argument("--json", action="store_true", help="emit machine-readable findings JSON")
    args = parser.parse_args(argv)

    source = f"dir:{args.deployed_dir}" if args.deployed_dir else args.nt_host
    try:
        repo = fetch_repo(args.repo_dir, args.ref, args.repo_subdir)
        deployed = (fetch_deployed_dir(args.deployed_dir) if args.deployed_dir
                    else fetch_deployed_ssh(args.nt_host, args.addon_dir, args.ssh_bin, args.ssh_timeout))
    except RuntimeError as exc:
        print(f"FAILED: nt-addon-parity source={source} ref={args.ref} error={exc}", file=sys.stderr)
        print(f"SUMMARY: nt-addon-parity source={source} ref={args.ref} status=operational_failure")
        return 2

    findings = evaluate(repo, deployed, args.ignore_untracked)
    drifted_files = {finding.file for finding in findings}
    undeployed = sorted(name for name in repo if name in UNDEPLOYED_BY_DESIGN and name not in deployed)
    in_parity = sorted(set(repo) - drifted_files - set(undeployed))

    if args.json:
        print(json.dumps({
            "source": source,
            "ref": args.ref,
            "tracked": sorted(repo),
            "in_parity": in_parity,
            "undeployed_by_design": undeployed,
            "findings": [asdict(finding) for finding in findings],
        }, sort_keys=True))
    else:
        for name in in_parity:
            print(f"OK: {name} version={extract_version(repo[name])} sha={sha(normalize(repo[name]))[:16]}")
        for name in undeployed:
            print(f"SKIP: {name} undeployed_by_design (absent from the box as intended)")
        for finding in findings:
            print(format_finding(finding))

    print(
        f"SUMMARY: nt-addon-parity source={source} ref={args.ref} "
        f"tracked={len(repo)} deployed={len(deployed)} in_parity={len(in_parity)} "
        f"findings={len(findings)} status={'drift' if findings else 'parity'}"
    )
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
