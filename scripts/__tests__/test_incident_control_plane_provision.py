from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from provision_incident_control_plane import main  # noqa: E402


RESPONDER = "a" * 64
DORAX = "b" * 64
OWNER = "c" * 64


def test_provisioner_derives_and_reports_only_public_keys(tmp_path, capsys):
    key = tmp_path / "private.key"
    key.write_text("not-to-be-exposed\n")
    key.chmod(stat.S_IRUSR | stat.S_IWUSR)
    switch = tmp_path / "kill"
    switch.write_text("pause\n")
    switch.chmod(stat.S_IRUSR | stat.S_IWUSR)
    derive = tmp_path / "derive"
    derive.write_text(f"#!/bin/sh\nprintf '%s\\n' '{RESPONDER}'\n")
    derive.chmod(0o700)
    config = tmp_path / "control.env"

    assert main([
        "--config", str(config), "--responder-key-file", str(key),
        "--derive-pubkey-command", f"{derive} --key-file {{key_file}}",
        "--dorax-pubkey", DORAX, "--owner-pubkey", OWNER,
        "--host-kill-switch", str(switch),
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"dorax_pubkey": DORAX, "owner_pubkey": OWNER, "responder_pubkey": RESPONDER, "valid": True}
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert "not-to-be-exposed" not in config.read_text()

    assert main(["--config", str(config), "--check"]) == 0
    assert "not-to-be-exposed" not in capsys.readouterr().out


def test_provisioner_rejects_insecure_key_without_reading_it(tmp_path, capsys):
    key = tmp_path / "key"
    key.write_text("private")
    key.chmod(0o644)
    derive = tmp_path / "derive"
    derive.write_text("#!/bin/sh\nprintf '%064d\\n' 0\n")
    derive.chmod(0o700)
    assert main([
        "--config", str(tmp_path / "control.env"), "--responder-key-file", str(key),
        "--derive-pubkey-command", str(derive), "--dorax-pubkey", DORAX,
        "--owner-pubkey", OWNER, "--host-kill-switch", str(tmp_path / "kill"),
    ]) == 2
    assert "private" not in capsys.readouterr().out
