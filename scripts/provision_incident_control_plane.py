#!/usr/bin/env python3
"""Provision or verify the responder-only, mode-0600 control-plane config.

The helper never reads, prints, serializes, or places private key bytes in an
environment.  A host operator supplies an absolute public-key derivation
command containing ``{key_file}``; only its one canonical public-key line is
accepted and reported.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Sequence

from incident_control_plane import ControlPlaneConfigurationError, load_control_plane_config

_HEX = frozenset("0123456789abcdef")
DORAX_SYSTEMD_UNIT = "buzz-agent-dorax.service"
DORAX_AGENT_ENV_PATH = "/var/lib/buzz-agents/dorax/agent.env"
DORAX_AGENT_PUBKEY_FIELD = "BUZZ_AGENT_PUBKEY"
DORAX_ALLOWLIST_ARGV = ("--respond-to", "allowlist", "--respond-to-allowlist")


def _pubkey(value: str) -> str:
    value = value.strip()
    if len(value) != 64 or any(char not in _HEX for char in value):
        raise ValueError("public key must be exactly 64 lowercase hexadecimal characters")
    return value


def derive_public_key(command: str, key_file: str) -> str:
    """Run a bounded absolute-path derivation command without a shell."""
    if not os.path.isabs(key_file):
        raise ValueError("key file path must be absolute")
    metadata = os.stat(key_file, follow_symlinks=False)
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError("key file must be a mode-0600 regular file")
    argv = shlex.split(command)
    if not argv or not os.path.isabs(argv[0]) or any("{key_file}" not in part and "{" in part for part in argv):
        raise ValueError("derivation command must use an absolute executable and optional {key_file}")
    argv = [part.replace("{key_file}", key_file) for part in argv]
    completed = subprocess.run(argv, check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, env={"PATH": "/usr/bin:/bin"})
    if completed.returncode != 0 or len(completed.stdout.encode("utf-8")) > 128 or completed.stderr:
        raise ValueError("public-key derivation failed")
    return _pubkey(completed.stdout)


def _write_config(path: str, values: dict[str, str]) -> None:
    target = Path(path)
    if not target.is_absolute():
        raise ValueError("config path must be absolute")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            for key in sorted(values):
                handle.write(f"{key}={values[key]}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _public_report(config_path: str) -> int:
    """Report public identities and the unverified real DoraX runtime contract only."""
    config = load_control_plane_config({"RALPH_INCIDENT_CONTROL_ENV": config_path})
    print(json.dumps({
        "alert_author_pubkey": config.alert_author_pubkey,
        "dorax_pubkey": config.dorax_pubkey,
        "dorax_runtime_contract_check": {
            "expected_active_state": "active",
            "expected_execstart_argv": [*DORAX_ALLOWLIST_ARGV, config.responder_pubkey],
            "live_verified": False,
            "mention_required": True,
            "original_thread_binding": {
                "check": "ralph_pure_contract",
                "systemd_surface": None,
            },
            "public_key_source": {
                "expected_value": config.dorax_pubkey,
                "field": DORAX_AGENT_PUBKEY_FIELD,
                "owner_only": True,
                "path": DORAX_AGENT_ENV_PATH,
            },
            "systemd_show_command": [
                "/usr/bin/systemctl", "show", DORAX_SYSTEMD_UNIT,
                "--property=ActiveState", "--property=ExecStart", "--value",
            ],
            "systemd_unit": DORAX_SYSTEMD_UNIT,
        },
        "owner_pubkey": config.owner_pubkey,
        "responder_pubkey": config.responder_pubkey,
        "valid": True,
    }, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision/verify responder control-plane public identities")
    parser.add_argument("--config", required=True, help="absolute mode-0600 host-local config path")
    parser.add_argument("--check", action="store_true", help="validate and report public identities only")
    parser.add_argument("--responder-key-file", help="absolute mode-0600 responder private-key file path")
    parser.add_argument("--derive-pubkey-command", help="absolute command, with optional {key_file}, that prints one pubkey")
    parser.add_argument("--alert-author-pubkey")
    parser.add_argument("--dorax-pubkey")
    parser.add_argument("--owner-pubkey")
    parser.add_argument("--host-kill-switch")
    args = parser.parse_args(argv)
    try:
        if args.check:
            if any((args.responder_key_file, args.derive_pubkey_command, args.alert_author_pubkey, args.dorax_pubkey, args.owner_pubkey, args.host_kill_switch)):
                parser.error("--check accepts only --config")
            return _public_report(args.config)
        if not all((args.responder_key_file, args.derive_pubkey_command, args.alert_author_pubkey, args.dorax_pubkey, args.owner_pubkey, args.host_kill_switch)):
            parser.error("provisioning requires responder key derivation, alert-author/DoraX/owner public keys, and host kill switch")
        responder = derive_public_key(args.derive_pubkey_command, args.responder_key_file)
        alert_author = _pubkey(args.alert_author_pubkey)
        dorax = _pubkey(args.dorax_pubkey)
        owner = _pubkey(args.owner_pubkey)
        if len({responder, alert_author, dorax, owner}) != 4:
            raise ValueError("responder, alert author, DoraX, and owner public keys must be distinct")
        if not os.path.isabs(args.host_kill_switch):
            raise ValueError("host kill switch path must be absolute")
        _write_config(args.config, {
            "RALPH_ALERT_AUTHOR_PUBKEY": alert_author,
            "RALPH_DORAX_PUBKEY": dorax,
            "RALPH_OWNER_PUBKEY": owner,
            "RALPH_RESPONDER_HOST_KILL_SWITCH": args.host_kill_switch,
            "RALPH_RESPONDER_PUBKEY": responder,
        })
        return _public_report(args.config)
    except (ControlPlaneConfigurationError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": type(exc).__name__, "valid": False}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
