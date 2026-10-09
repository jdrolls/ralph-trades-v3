from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import provision_incident_control_plane as provision  # noqa: E402
from provision_incident_control_plane import main  # noqa: E402


RESPONDER = "a" * 64
DORAX = "c" * 64


def _fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    key = tmp_path / "private.key"
    key.write_text("not-to-be-exposed\n")
    key.chmod(stat.S_IRUSR | stat.S_IWUSR)
    switch = tmp_path / "kill"
    switch.write_text("pause\n")
    switch.chmod(stat.S_IRUSR | stat.S_IWUSR)
    derive = tmp_path / "derive"
    derive.write_text(f"#!/bin/sh\nprintf '%s\\n' '{RESPONDER}'\n")
    derive.chmod(0o700)
    return key, switch, derive


def test_provisioner_derives_and_reports_only_public_keys(tmp_path, capsys):
    key, switch, derive = _fixture(tmp_path)
    config = tmp_path / "control.env"

    assert main([
        "--config", str(config), "--responder-key-file", str(key),
        "--derive-pubkey-command", f"{derive} --key-file {{key_file}}",
        "--dorax-pubkey", DORAX, "--host-kill-switch", str(switch),
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "dorax_pubkey": DORAX,
        "host_kill_switch": str(switch),
        "responder_pubkey": RESPONDER,
        "valid": True,
    }
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    written = config.read_text()
    assert "not-to-be-exposed" not in written
    # Retired Buzz-era keys (#2121) are no longer written.
    assert sorted(line.split("=", 1)[0] for line in written.splitlines()) == [
        "RALPH_DORAX_PUBKEY", "RALPH_RESPONDER_HOST_KILL_SWITCH", "RALPH_RESPONDER_PUBKEY",
    ]

    assert main(["--config", str(config), "--check"]) == 0
    assert "not-to-be-exposed" not in capsys.readouterr().out


def test_provisioner_check_accepts_pre_2121_live_config_with_retired_keys(tmp_path, capsys):
    _key, switch, _derive = _fixture(tmp_path)
    config = tmp_path / "control.env"
    config.write_text(
        f"RALPH_ALERT_AUTHOR_PUBKEY={'b' * 64}\nRALPH_DORAX_PUBKEY={DORAX}\nRALPH_OWNER_PUBKEY={'d' * 64}\n"
        f"RALPH_RESPONDER_HOST_KILL_SWITCH={switch}\nRALPH_RESPONDER_PUBKEY={RESPONDER}\n"
    )
    config.chmod(0o600)

    assert main(["--config", str(config), "--check"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True and payload["dorax_pubkey"] == DORAX
    assert "owner_pubkey" not in payload and "alert_author_pubkey" not in payload


@pytest.mark.parametrize("bad", ("", "C" * 64, "c" * 63, RESPONDER))
def test_provisioner_requires_explicit_valid_distinct_dorax_pubkey(tmp_path, capsys, bad):
    key, switch, derive = _fixture(tmp_path)
    config = tmp_path / "control.env"
    argv = [
        "--config", str(config), "--responder-key-file", str(key),
        "--derive-pubkey-command", str(derive), "--dorax-pubkey", bad, "--host-kill-switch", str(switch),
    ]
    if bad == "":
        with pytest.raises(SystemExit):
            main(argv)
    else:
        assert main(argv) == 2
    assert not config.exists()


def test_provisioner_has_no_buzz_agent_dependency_and_rejects_retired_flags(tmp_path):
    source = Path(provision.__file__).read_text()
    assert "buzz-agent" not in source and "BUZZ_AGENT" not in source
    key, switch, derive = _fixture(tmp_path)
    for retired in ("--owner-pubkey", "--alert-author-pubkey"):
        with pytest.raises(SystemExit):
            main([
                "--config", str(tmp_path / "control.env"), "--responder-key-file", str(key),
                "--derive-pubkey-command", str(derive), "--dorax-pubkey", DORAX,
                "--host-kill-switch", str(switch), retired, "d" * 64,
            ])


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
        "--host-kill-switch", str(tmp_path / "kill"),
    ]) == 2
    assert "private" not in capsys.readouterr().out
