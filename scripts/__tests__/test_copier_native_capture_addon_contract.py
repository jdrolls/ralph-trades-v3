from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/ninjatrader-console"))
import copier_native_capture_v1 as protocol
import collect_copier_structure as collector


OBSERVER = (ROOT / "services/nt-webhook/RalphCopierNativeObserver.cs").read_text()
SIGNER = OBSERVER
PREFLIGHT = (ROOT / "scripts/ninjatrader-console/Test-RalphPassiveCollector.ps1").read_text()


def test_addon_capture_schema_matches_closed_python_protocol_and_signs_after_all_fields():
    method = OBSERVER.split("private static JObject BuildSignedPreActionCapture", 1)[1].split(
        "private static bool LeaseMatches", 1)[0]
    emitted = set(re.findall(r'capture\.Add\("([a-z0-9_]+)"', method))
    emitted.update({"observer_addon_sha256", "observer_addon_mvid", "observer_source_sha256",
                    "activation_receipt_digest"})
    assert emitted == protocol._FIELDS
    assert method.index('capture.Add("authoritative_topology", false)') < method.index(
        'capture.Add("signature", RalphNativeCaptureSigner.Sign(capture))')
    assert "source_roster_digest" in emitted
    assert "account_name" not in emitted and "raw_view" not in emitted


def test_roster_tokens_are_attempt_scoped_and_never_emit_native_names():
    assert '"copier-observer-post-action-v2/other-identity\\0"' in SIGNER
    assert 'durableIntentId + "\\0" + executionClaimId + "\\0" + nonce' in SIGNER
    assert "HMACSHA256" in SIGNER and "nameBytes" in SIGNER
    assert "capture.Add(\"source_roster_digest\", snapshot.SourceRosterDigest)" in OBSERVER
    assert "capture.Add(\"native_account\"" not in OBSERVER
    assert "capture.Add(\"account_name\"" not in OBSERVER
    assert '"copier-observer-post-action-v2/other-identity\\0"' in SIGNER
    assert 'members.Add(new JObject { { "identity", "SimRalph-147" }, { "kind", "target" } })' in SIGNER
    assert '"copier-observer-post-action-v2"' in SIGNER


def test_signer_requires_existing_protected_owner_key_without_creation_or_secret_logging():
    assert "native-observer.key" in SIGNER
    assert "WellKnownSidType.LocalSystemSid" in SIGNER
    assert "WellKnownSidType.BuiltinAdministratorsSid" in SIGNER
    assert "owner.Equals(system)" in SIGNER
    assert "RequireProtectedAcl(Directory.GetAccessControl(directory))" in SIGNER
    assert "rules.Count != 2" in SIGNER
    assert "FileMode.Create(" not in SIGNER
    assert "Assembly.GetExecutingAssembly()" in SIGNER
    assert "assembly.ManifestModule.ModuleVersionId" in SIGNER
    assert "assembly.Location" in SIGNER
    assert "activation-receipt.json" in SIGNER
    assert "observer_addon_sha256" in SIGNER and "observer_source_sha256" in SIGNER
    assert "activation_receipt_digest" in SIGNER
    assert "Directory.CreateDirectory" not in SIGNER
    assert "Console.Write" not in SIGNER and "Debug.Write" not in SIGNER
    assert "Array.Clear(key, 0, key.Length)" in SIGNER


def test_native_capture_preflight_pins_both_signing_and_observer_sources():
    assert "@addon/RalphNativeCaptureSigner.cs" not in collector.NATIVE_CAPTURE_SOURCE_FILES
    assert "@addon/RalphCopierNativeObserver.cs" in collector.NATIVE_CAPTURE_SOURCE_FILES
    assert "copier_native_capture_v1.py" in collector.NATIVE_CAPTURE_SOURCE_FILES
    assert "ninjatrader-console/collect_native_copier_preaction_capture.py" in collector.NATIVE_CAPTURE_SOURCE_FILES
    assert "migrate_2026-09-30_1617_native_capture_v1.sql" in collector.NATIVE_CAPTURE_SOURCE_FILES
    assert "[switch]$NativeCapture" in PREFLIGHT
    collector_source = (ROOT / "scripts/ninjatrader-console/collect_copier_structure.py").read_text()
    assert "argv.append('-NativeCapture')" in collector_source
