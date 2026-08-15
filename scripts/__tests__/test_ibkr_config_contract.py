"""Linux-runnable contracts for NT 8.1.8.1 Config.xml repair."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

_PS1 = Path(__file__).parents[1] / "ninjatrader-ibkr" / "Set-RalphIbkrConfig.ps1"
_PS = _PS1.read_text(encoding="utf-8")


def test_source_is_ascii_for_windows_powershell_51():
    source = _PS1.read_text(encoding="utf-8")
    assert source.isascii()


def test_utf8_json_contract_preserves_unicode_connection_names_at_every_read_site():
    connection_name = "Kinetick \u2014 End Of Day (Free)"
    manifest = {"status": "complete", "baseline": {"connections": [{"name": connection_name}]}}
    # ConvertTo-Json emits Unicode characters, and Write-AtomicJson writes its
    # output as BOM-less UTF-8. The same byte sequence must decode losslessly.
    written = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    assert written.startswith(b'{"status"')
    assert connection_name.encode("utf-8") in written
    assert json.loads(written.decode("utf-8"))["baseline"]["connections"][0]["name"] == connection_name

    writer = _PS[_PS.index("function Write-AtomicJson"):_PS.index("function Read-JsonUtf8")]
    reader = _PS[_PS.index("function Read-JsonUtf8"):_PS.index("function Read-BaselineFromManifest")]
    baseline_reader = _PS[_PS.index("function Read-BaselineFromManifest"):_PS.index("function Invoke-Apply")]
    rollback = _PS[_PS.index("function Invoke-Rollback"):_PS.index("\ntry {", _PS.index("function Invoke-Rollback"))]
    assert "System.Text.UTF8Encoding($false)" in writer
    assert "System.Text.UTF8Encoding($false, $true)" in reader
    assert "[System.IO.File]::ReadAllBytes($Path)" in reader
    assert "$json | ConvertFrom-Json" in reader
    assert "Get-Content" not in _PS
    assert "Read-JsonUtf8 $Path" in baseline_reader
    assert "Read-JsonUtf8 $manifest.baseline_json" in baseline_reader
    assert "Read-JsonUtf8 $ManifestPath" in rollback
    assert _PS.count("ConvertFrom-Json") == 1


LIVE_SHAPE = """<?xml version="1.0" encoding="utf-8"?>
<NinjaTrader>
  <ConnectOptions>
    <TradovateOptions><CanManageOrders>true</CanManageOrders><ConnectOnStartup>true</ConnectOnStartup><Name>Apex Tradovate</Name><Provider>Provider31</Provider><User>apex-user</User><Password>not-a-baseline-secret</Password></TradovateOptions>
    <NinjaTraderRithmicOptions><ConnectOnStartup>true</ConnectOnStartup><Name>Bulenox - Rithmic</Name><Provider>Provider19</Provider><AccessToken>not-a-baseline-token</AccessToken></NinjaTraderRithmicOptions>
    <TradovateOptions><ConnectOnStartup>true</ConnectOnStartup><Name>Goat Tradovate</Name><Provider>Provider31</Provider></TradovateOptions>
    <TradovateOptions><ConnectOnStartup>true</ConnectOnStartup><Name>Lucid Tradovate</Name><Provider>Provider31</Provider></TradovateOptions>
    <TradovateOptions><ConnectOnStartup>true</ConnectOnStartup><Name>MFFU Tradovate</Name><Provider>Provider31</Provider></TradovateOptions>
    <TradovateOptions><ConnectOnStartup>true</ConnectOnStartup><Name>Tradify Tradovate</Name><Provider>Provider31</Provider></TradovateOptions>
    <KinetickOptions><ConnectOnStartup>false</ConnectOnStartup><Name>Kinetick</Name><Provider>Provider4</Provider><MdAccessToken>not-a-baseline-md-token</MdAccessToken></KinetickOptions>
    <PlaybackOptions><ConnectOnStartup>false</ConnectOnStartup><Name>Playback</Name><Provider>Playback</Provider></PlaybackOptions>
    <SimulatorOptions><ConnectOnStartup>false</ConnectOnStartup><Name>Simulation</Name><Provider>Simulation</Provider></SimulatorOptions>
  </ConnectOptions>
  <MarketDataOptions><MarketDataOptions>
    <PreferredRealtimeFutureConnection>Provider31</PreferredRealtimeFutureConnection>
    <PreferredFutureConnection>Unknown</PreferredFutureConnection>
  </MarketDataOptions></MarketDataOptions>
</NinjaTrader>"""


def direct_options(xml: str) -> list[ET.Element]:
    root = ET.fromstring(xml)
    assert root.tag == "NinjaTrader"
    options = root.find("ConnectOptions")
    assert options is not None
    return list(options)


def option_identity(option: ET.Element) -> tuple[str, str, str, str]:
    return (option.tag, option.findtext("Name", ""), option.findtext("Provider", ""), option.findtext("ConnectOnStartup", ""))


def test_live_fixture_is_observed_nine_element_direct_nt_shape():
    options = direct_options(LIVE_SHAPE)
    assert len(options) == 9
    assert {option.tag for option in options} == {"TradovateOptions", "NinjaTraderRithmicOptions", "KinetickOptions", "PlaybackOptions", "SimulatorOptions"}
    assert "SimOptions" not in LIVE_SHAPE and "CQG" not in LIVE_SHAPE and "Continuum" not in LIVE_SHAPE
    prop = {(name, provider) for _, name, provider, startup in map(option_identity, options) if startup == "true"}
    assert prop == {("Apex Tradovate", "Provider31"), ("Bulenox - Rithmic", "Provider19"), ("Goat Tradovate", "Provider31"), ("Lucid Tradovate", "Provider31"), ("MFFU Tradovate", "Provider31"), ("Tradify Tradovate", "Provider31")}


def test_baseline_has_safe_fields_and_digest_not_raw_credential_bearing_xml():
    for credential_value in ("not-a-baseline-secret", "not-a-baseline-token", "not-a-baseline-md-token"):
        assert credential_value in LIVE_SHAPE
        assert credential_value not in _PS
    assert "function Get-OuterXmlSha256" in _PS
    assert "[System.Text.Encoding]::UTF8.GetBytes($Option.OuterXml)" in _PS
    assert "outer_xml_sha256" in _PS
    assert "connection_content_contract" in _PS
    assert "baseline_contains_no_connection_values = $true" in _PS
    assert "outer_xml = $Option.OuterXml" not in _PS
    assert "outer_xml = $entry.outer_xml" not in _PS
    assert "$entry.outer_xml_sha256" in _PS
    for safe_field in ("element_name", "name", "provider", "connect_on_startup"):
        assert safe_field in _PS


def test_script_pins_live_root_direct_options_and_nested_preferences():
    shape = _PS[_PS.index("function Get-NtShape"):_PS.index("function Get-DirectOptionElements")]
    direct = _PS[_PS.index("function Get-DirectOptionElements"):_PS.index("function Get-OuterXmlSha256")]
    identity = _PS[_PS.index("function Get-OptionIdentity"):_PS.index("function Get-IbkrNamedOptions")]
    assert "SelectSingleNode('/NinjaTrader')" in shape
    assert "DocumentElement.LocalName -ne 'NinjaTrader'" in shape
    assert "DocumentElement.Name -ne 'NinjaTrader'" not in shape
    assert "SelectSingleNode('/NinjaTrader/ConnectOptions')" in shape
    assert "SelectSingleNode('/NinjaTrader/MarketDataOptions/MarketDataOptions')" in shape
    assert "ChildNodes | Where-Object { $_ -is [System.Xml.XmlElement] }" in direct
    assert "$($option.LocalName)" in direct
    assert "element_name = $Option.LocalName" in identity
    assert "/Configuration" not in _PS and "SelectSingleNode('Connections')" not in _PS


def test_ibkr_name_conflicts_and_duplicates_fail_closed_before_mutation():
    conflict = _PS[_PS.index("function Get-IbkrNamedOptions"):_PS.index("function Get-Baseline")]
    serializer = _PS[_PS.index("function Get-IbOptionsElement"):_PS.index("function Set-IbkrConnection")]
    assert "(Get-ChildText $_ 'Name') -eq $IbkrConnectionName" in conflict
    assert "$named.Count -gt 1" in conflict
    assert "$named[0].LocalName -ne 'IBOptions'" in conflict
    assert "$named[0].Name -ne 'IBOptions'" not in conflict
    assert "DocumentElement.LocalName -ne 'IBOptions'" in serializer
    assert "DocumentElement.Name -ne 'IBOptions'" not in serializer
    set_connection = _PS[_PS.index("function Set-IbkrConnection"):_PS.index("function Assert-ValidatedConfig")]
    assert "Get-IbkrNamedOptions $options" in set_connection
    assert set_connection.index("Get-IbkrNamedOptions") < set_connection.index("Get-IbOptionsElement")


def test_iboptions_contract_derives_live_dll_from_programfiles_and_uses_porttws_not_port():
    assert '$NinjaTraderCoreDll = "$env:ProgramFiles\\NinjaTrader 8\\bin\\NinjaTrader.Core.dll"' in _PS
    assert "C:\\Program Files\\NinjaTrader 8\\bin\\NinjaTrader.Core.dll" not in _PS
    assert "$opts.PortTws = $IbkrPortTws" in _PS and "'PortTws'" in _PS
    assert re.search(r"\$opts\.Port\s*=", _PS) is None
    for literal in ("$opts.Name", "$opts.Provider", "$opts.Host", "$opts.ClientId", "$opts.CanManageOrders", "$opts.CheckForMarketData", "$opts.ConnectOnStartup"):
        assert literal in _PS


def test_validation_compares_nonowned_digests_and_all_required_values():
    assert "Get-OuterXmlSha256 $current" in _PS
    assert "digest-preserved" in _PS
    assert "baselineConnections" in _PS and "currentConnections" in _PS
    for marker in ("expected exactly one direct <IBOptions>", "IBOptions PortTws must be", "IBOptions Provider must be InteractiveBrokers", "IBOptions CanManageOrders must be false"):
        assert marker in _PS
    assert "foreach ($preference in @('PreferredRealtimeFutureConnection', 'PreferredFutureConnection'))" in _PS
    assert 'throw "Validation failed: $preference must be $IbkrProvider."' in _PS


def test_apply_and_rollback_use_same_volume_atomic_replace_and_millisecond_names():
    atomic = _PS[_PS.index("function Write-Atomic"):_PS.index("function Read-BaselineFromManifest")]
    assert "[System.IO.File]::Replace($TempPath, $Destination, $swapBackup)" in atomic
    assert "swap-backup-" in atomic
    assert "Join-Path $destinationDirectory" in atomic
    assert "Remove-Item -LiteralPath $swapBackup -Force -ErrorAction Stop" in atomic
    assert "non-authoritative" in atomic
    assert "$null)" not in atomic
    assert re.search(r"\[System\.IO\.File\]::Replace\([^\n]*\$null", _PS) is None
    assert "Move-Item" not in atomic
    assert "same volume" in atomic
    assert "Write-Atomic $temp $Destination" in atomic
    assert "yyyyMMdd-HHmmss-fff" in _PS
    assert 'Documents\\NinjaTrader 8\\Config.xml' in _PS
    assert "Rollback aborted" in _PS and "sha256_restored" in _PS


def test_pending_manifest_is_durable_before_swap_and_finalized_after_live_validation():
    apply = _PS[_PS.index("function Invoke-Apply"):_PS.index("function Invoke-Verify")]
    rollback_start = _PS.index("function Invoke-Rollback")
    rollback = _PS[rollback_start:_PS.index("\ntry {", rollback_start)]
    pending_write = apply.index("Write-AtomicJson $manifest $manifestPath")
    config_swap = apply.index("Write-Atomic $temp $ConfigPath")
    live_validation = apply.index("Assert-ValidatedConfig $live $baseline")
    complete_status = apply.index("$manifest.status = 'complete'")
    complete_write = apply.index("Write-AtomicJson $manifest $manifestPath", pending_write + 1)

    assert "status = 'pending'" in apply
    assert pending_write < config_swap < live_validation < complete_status < complete_write
    assert "Read-BaselineFromManifest" in rollback
    manifest_reader = _PS[_PS.index("function Read-BaselineFromManifest"):_PS.index("function Invoke-Apply")]
    assert "@('pending', 'complete')" in manifest_reader


def test_verify_stream_output_is_not_captured_by_exit_and_keeps_documented_codes():
    verify = _PS[_PS.index("function Invoke-Verify"):_PS.index("function Invoke-Rollback")]
    assert "exit (Invoke-Verify)" not in _PS
    assert re.search(r"exit\s*\(\s*Invoke-", _PS) is None
    assert "$script:ExitCode = 0" in _PS
    assert "return 0" not in verify and "return 1" not in verify and "return 2" not in verify
    for code in ("2", "1", "0"):
        assert f"$script:ExitCode = {code}" in verify
    assert re.search(r"'verify'\s*\{\s*Invoke-Verify;\s*exit \$script:ExitCode\s*\}", _PS)
    assert re.search(r"catch \{\s*Write-Error \$_\s*if \(\$Mode -eq 'verify'\) \{ exit 2 \}\s*exit 1\s*\}", _PS)
