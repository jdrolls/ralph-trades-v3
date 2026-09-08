"""Exercise the generated PowerShell DLL-string probe with synthetic PE bytes.

This is skipped on Unix hosts without PowerShell. On a Windows runner it invokes
the real checker with a fake SSH transport, captures the encoded probe source,
and executes its decoder against even, odd, empty, and missing marker buffers.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts" / "nt_addon_loaded_check.sh"


class GeneratedProbeTests(unittest.TestCase):
    def test_utf16_marker_detection_at_both_byte_parities(self) -> None:
        powershell = shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
        if powershell is None:
            self.skipTest("PowerShell is required to execute the generated probe")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            capture = tmp_path / "encoded.txt"
            fake_ssh = tmp_path / "fake-ssh"
            fake_ssh.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "command = sys.argv[2]\n"
                "encoded = command.rsplit(' ', 1)[-1]\n"
                "open(os.environ['CAPTURE'], 'w').write(encoded)\n"
                "print('PROBE|v1')\n"
                "print('CS_SHA|MISSING')\n"
                "print('DLL_MTIME|1')\n"
                "print('NTPROC|none')\n"
                "print('PROBE_END')\n",
                encoding="utf-8",
            )
            fake_ssh.chmod(0o755)

            env = os.environ.copy()
            env.update(SSH_BIN=str(fake_ssh), CAPTURE=str(capture))
            env.pop("NT_ADDON_SSH_JUMP", None)
            subprocess.run(
                ["bash", str(CHECK), "--json"],
                cwd=ROOT,
                env=env,
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            encoded = capture.read_text(encoding="ascii")
            generated = base64.b64decode(encoded).decode("utf-16le")

            start = generated.index("  # ECMA-335 #US entries")
            end = generated.index("} else { Write-Output \"DLL_MTIME|MISSING\" }", start)
            decoder = generated[start:end]
            decoder = decoder.replace(
                "  $bytes = [System.IO.File]::ReadAllBytes($dll)",
                "$bytes = [byte[]]@(__BYTES__)",
            )

            marker = "FILL_REPLAY_SUPPRESSED"
            marker_bytes = ",".join(str(b) for b in marker.encode("utf-16le"))
            for name, fixture, expected in (
                ("empty", "", "False"),
                ("one-byte", "0", "False"),
                ("missing", "1,2,3,4", "False"),
                ("even", marker_bytes, "True"),
                ("odd", "0," + marker_bytes, "True"),
            ):
                script = decoder.replace("__BYTES__", fixture)
                result = subprocess.run(
                    [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertIn(f"DLLSTR|{marker}|{expected}", result.stdout, name)


if __name__ == "__main__":
    unittest.main()
