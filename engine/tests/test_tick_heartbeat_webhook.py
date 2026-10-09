"""Tests for issue #571 Ask #2 — /tick_heartbeat webhook endpoint contract.

server.py is a stdlib BaseHTTPRequestHandler (no existing unit tests). We pin the
contract that ISC-2 asserts — the required-field set, the routing hook, the
insert target — so a reword can't silently drop `last_tick_utc` (whose absence
would let a NULL-clock heartbeat store) or unroute the endpoint. Loaded by file
path with the token env set (server.py sys.exits at import without it).
psycopg2 is imported at module top, so importorskip when it is absent.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")

_SERVER_PATH = (
    Path(__file__).resolve().parents[2]
    / "services" / "nt-webhook" / "server.py"
)

if not _SERVER_PATH.exists():
    pytest.skip("services/nt-webhook/server.py not present", allow_module_level=True)

os.environ.setdefault("RALPH_NT_WEBHOOK_TOKEN", "test-token-for-import")
_spec = importlib.util.spec_from_file_location("_t571_nt_webhook_server", _SERVER_PATH)
_server = importlib.util.module_from_spec(_spec)
sys.modules["_t571_nt_webhook_server"] = _server
_spec.loader.exec_module(_server)


def test_required_fields_pin():
    # instrument + last_tick_utc are load-bearing: last_tick_utc is the liveness
    # clock; without it the executor detector has nothing to compare.
    assert _server.HEARTBEAT_REQUIRED_FIELDS == ("instrument", "last_tick_utc")


def test_insert_targets_nt_tick_heartbeats():
    sql = _server.HEARTBEAT_INSERT_SQL
    assert "nt_tick_heartbeats" in sql
    for col in ("instrument", "last_tick_utc", "tick_count", "source", "provider", "raw_json"):
        assert col in sql


def test_insert_sql_includes_provider_column():
    # Issue #1590 ISC-18: the INSERT must carry the provider column so
    # heartbeat evidence identifies the data source (IBKR, Rithmic, etc.).
    sql = _server.HEARTBEAT_INSERT_SQL
    assert "provider" in sql


def test_handler_extracts_provider():
    # Issue #1590 ISC-18: the handler must extract the provider field from
    # the payload (optional — backward compat with older addon versions).
    import inspect
    src = inspect.getsource(_server.Handler._handle_tick_heartbeat)
    assert "provider" in src


def test_handler_routes_tick_heartbeat():
    # The POST router must dispatch /tick_heartbeat and the handler method exists.
    assert hasattr(_server.Handler, "_handle_tick_heartbeat")
    import inspect
    src = inspect.getsource(_server.Handler.do_POST)
    assert "/tick_heartbeat" in src
    assert "_handle_tick_heartbeat" in src


# ── Issue #1590 ISC-18: C# ResolveProvider source-contract tests ──────────

_CS_PATH = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "RalphTickHeartbeatExporter.cs"
if not _CS_PATH.exists():
    pytest.skip("RalphTickHeartbeatExporter.cs not present", allow_module_level=True)

_CS = _CS_PATH.read_text()


def test_restart_safe_subscriptions_coexist_with_provider_owner_attribution():
    # Issue #1590 must retain the deployed restart protections: fixed startup
    # seeds and per-account order/position snapshots. These checks live next to
    # provider-owner attribution so a future attribution-only replacement cannot
    # silently remove the liveness protections.
    # 2026-10-09: the hardcoded SEP26 seed list went stale (expired contracts,
    # only GC/MGC hooked). Seeds are now root-resolved front contracts plus a
    # static fallback list; scripts/__tests__/test_nt_heartbeat_front_seeds.py
    # pins the full contract.
    assert "private static readonly string[] SEED_INSTRUMENTS" not in _CS
    seed_start = _CS.index("private static readonly string[] FALLBACK_FRONT_CONTRACTS")
    seed_end = _CS.index("};", seed_start)
    actual_seeds = re.findall(r'"([A-Z0-9]+ \d\d-\d\d)"', _CS[seed_start:seed_end])
    for retired_seed in ("GC AUG26", "MGC AUG26", "MES SEP26", "ES SEP26", "PL OCT26"):
        assert retired_seed not in _CS[seed_start:seed_end]
    assert "ES 12-26" in actual_seeds and "GC 12-26" in actual_seeds

    active_start = _CS.index("else if (State == State.Active)")
    active_end = _CS.index("else if (State == State.Terminated)", active_start)
    active = _CS[active_start:active_end]
    assert "foreach (Account acct in Account.All)" in active
    assert "TrySubscribeAccount(acct);" in active
    assert "DiscoverExistingAccountInstruments(acct);" in active

    status_start = _CS.index("private void OnAccountStatusUpdate")
    status_end = _CS.index("private void DiscoverExistingAccountInstruments", status_start)
    status = _CS[status_start:status_end]
    assert "TrySubscribeAccount(e.Account);" in status
    assert "DiscoverExistingAccountInstruments(e.Account);" in status

    snapshot_start = _CS.index("private void DiscoverExistingAccountInstruments")
    snapshot_end = _CS.index("private void TrySubscribeAccount", snapshot_start)
    snapshot = _CS[snapshot_start:snapshot_end]
    assert "lock (acct.Orders)" in snapshot
    assert "foreach (Order order in acct.Orders)" in snapshot
    assert "TrySubscribeInstrument(order.Instrument);" in snapshot
    assert "ACCOUNT_ORDER_SNAPSHOT_FAILED" in snapshot
    assert "lock (acct.Positions)" in snapshot
    assert "foreach (Position position in acct.Positions)" in snapshot
    assert "TrySubscribeInstrument(position.Instrument);" in snapshot
    assert "ACCOUNT_POSITION_SNAPSHOT_FAILED" in snapshot
    assert snapshot.count("catch (Exception ex)") == 2
    assert "orderInstrumentCount > 0 || positionInstrumentCount > 0" in snapshot
    assert "ACCOUNT_SNAPSHOT_DISCOVERED" in snapshot

    # The restart protections and #1590's owner-attribution payload must ship
    # together rather than replacing one another.
    assert "string provider = ResolveProvider(full);" in _CS
    assert '["provider"]' in _CS and '= provider' in _CS
    assert "GetMarketDataStreams" in _CS
    assert "conn.Options.Provider" in _CS


def test_resolve_provider_uses_reflection_for_market_data_streams():
    # The new ResolveProvider must use reflection to inspect the non-public
    # per-connection MarketDataStreams dictionary (NT 8.1.8.1), never the
    # first connection name. The old naive implementation returned conn.Name.
    assert "GetMarketDataStreams" in _CS
    assert "MarketDataStreams" in _CS
    assert "BindingFlags.NonPublic" in _CS
    assert "Connection.Connections" in _CS
    assert "conn.Options.Provider" in _CS
    # The old first-connection fallback is gone.
    assert "conn.Name" not in _CS.split("ProviderLabel")[0] if "ProviderLabel" in _CS else True


def test_resolve_provider_uses_provider_enum_not_connection_name():
    # Attribution must use Connection.Options.Provider (the provider enum),
    # never the connection Name (a connection named "IBKR" configured for a
    # different provider must NOT report IBKR).
    assert "conn.Options.Provider" in _CS
    assert "ProviderLabel" in _CS
    assert "Provider.InteractiveBrokers" in _CS


def test_ibkr_is_exact_string_for_interactive_brokers():
    # ProviderLabel must return the exact string "IBKR" for
    # Provider.InteractiveBrokers, and provider.ToString() for others.
    assert "IBKR" in _CS
    assert "Provider.InteractiveBrokers" in _CS
    # The return line of ProviderLabel is: return provider == Provider.InteractiveBrokers ? "IBKR" : provider.ToString();
    assert "? \"IBKR\" :" in _CS or '? "IBKR" :' in _CS


def test_resolve_provider_returns_unknown_on_reflection_failure():
    # When reflection fails (missing field, malformed dictionary, or exception)
    # the method must return "unknown".
    assert 'return "unknown"' in _CS
    assert "RESOLVE_PROVIDER_REFLECTION_FAILED" in _CS
    assert "RESOLVE_PROVIDER_FAILED" in _CS


def test_resolve_provider_returns_unknown_on_ambiguity():
    # When multiple providers own the same instrument, return "unknown" and
    # log the ambiguity.
    assert "RESOLVE_PROVIDER_AMBIGUOUS" in _CS
    assert "owners.Count > 1" in _CS or "owners.Count -gt 1" in _CS


def test_resolve_provider_returns_unknown_on_unattributed():
    # When no connection owns the instrument's market-data stream, return
    # "unknown" and log.
    assert "RESOLVE_PROVIDER_UNATTRIBUTED" in _CS
    assert "owners.Count == 0" in _CS or "owners.Count -eq 0" in _CS or "no connection owns" in _CS


def test_resolve_provider_uses_instrument_full_name_matching():
    # The stream owner check must match exact Instrument.FullName.
    assert "IsInstrumentMatch" in _CS
    assert "inst.FullName" in _CS or "innerInst.FullName" in _CS
    assert "instrumentFullName" in _CS


def test_resolve_provider_checks_key_and_value_in_dictionary_entry():
    # ConnectionOwnsInstrument must check both the Key and Value of each
    # dictionary entry (defensive against different NT build shapes).
    assert "entryType.GetProperty" in _CS
    assert "KeyValuePair" in _CS
    assert "IsInstrumentMatch(key" in _CS
    assert "IsInstrumentMatch(value" in _CS


def test_resolve_provider_no_first_connection_fallback():
    # The old naive ResolveProvider returned the first connection name. The
    # new one must NOT have a fallback to first-connected-connection-name.
    # Ensure no iteration body returns conn.Name.
    assert "conn.Name" not in _CS.split("ConnectionOwnsInstrument")[0]


def test_resolve_provider_logs_all_failure_cases():
    # Unattributed, ambiguous, and reflection-failure cases must all produce
    # distinct log messages for operator grep-ability.
    assert "RESOLVE_PROVIDER_UNATTRIBUTED" in _CS
    assert "RESOLVE_PROVIDER_AMBIGUOUS" in _CS
    assert "RESOLVE_PROVIDER_REFLECTION_FAILED" in _CS
    assert "RESOLVE_PROVIDER_FAILED" in _CS


def test_addon_version_bumped():
    # Must be bumped for the #2115 feed self-heal (round 6) deployment.
    assert 'private const string ADDON_VERSION = "v2026-10-09-issue2115-feed-self-heal-v2";' in _CS


def test_addon_writes_atomic_non_secret_runtime_configuration_receipt():
    # The checker needs process identity and the final Configure result to
    # distinguish a stale User environment update from a restarted NT process.
    # Keep the receipt fields exact and prevent token/account data from entering
    # this readiness artifact.
    assert '"heartbeat-config-{ntPid}.json"' in _CS
    assert "Environment.SpecialFolder.LocalApplicationData" in _CS
    assert '"Ralph"' in _CS and '"TickHeartbeat"' in _CS
    assert '"addonVersion"' in _CS
    assert '"ntPid"' in _CS
    assert '"ntStartUnixSeconds"' in _CS
    assert '"configured"' in _CS
    assert "Math.Floor" in _CS
    assert "DateTimeKind.Utc" in _CS
    assert "File.WriteAllText(temporaryPath" in _CS
    assert "File.Replace(temporaryPath, path, null)" in _CS
    assert "File.Move(temporaryPath, path)" in _CS
    assert "CONFIG_RECEIPT_WRITE_FAILED configured=" in _CS
    assert "WriteConfigReceipt(false);" in _CS
    assert "WriteConfigReceipt(true);" in _CS


def test_addon_reads_only_user_scoped_token_and_fails_closed_without_it():
    # The Windows User scope is the deterministic contract shared by the
    # provisioned token and a restarted NinjaTrader process. A source literal,
    # process-scope fallback, or permissive placeholder would reintroduce the
    # exact source/runtime parity failure tracked by #1977.
    assert 'private const string AUTH_TOKEN_ENV = "RALPH_NT_WEBHOOK_TOKEN";' in _CS
    assert "EnvironmentVariableTarget.User" in _CS
    assert "Environment.GetEnvironmentVariable(" in _CS
    assert "string.IsNullOrWhiteSpace(token)" in _CS
    assert 'token.Equals("REPLACE_WITH_RALPH_NT_WEBHOOK_TOKEN", StringComparison.Ordinal)' in _CS
    assert "catch (Exception)" in _CS
    assert "char.IsControl(ch)" in _CS
    assert "Configure blocked" in _CS
    assert "exporter inactive" in _CS
    assert "if (!_configured)" in _CS
    assert "Active blocked" in _CS
    assert "EnvironmentVariableTarget.Process" not in _CS
    assert 'private const string AUTH_TOKEN       = ' not in _CS
    assert 'new AuthenticationHeaderValue("Bearer", authToken)' in _CS


def test_addon_tracks_and_emits_quote_snapshot_evidence_without_changing_last_clock():
    # #1592: Bid and Ask are independent timestamps/counters. They must not
    # advance LastTickUtc, which remains the existing liveness clock.
    state_start = _CS.index("private class TickState")
    state_end = _CS.index("private readonly Dictionary", state_start)
    state = _CS[state_start:state_end]
    for field in ("Bid", "Ask", "BidUtc", "AskUtc", "QuoteCountSinceHeartbeat"):
        assert field in state

    handler_start = _CS.index("private void OnMarketData")
    handler_end = _CS.index("// ── Heartbeat push", handler_start)
    handler = _CS[handler_start:handler_end]
    assert "MarketDataType.Last" in handler
    assert "MarketDataType.Bid" in handler
    assert "MarketDataType.Ask" in handler
    assert "if (tickUtc > st.LastTickUtc)" in handler
    assert "st.LastTickUtc = tickUtc;" in handler
    # Assignment to the Last clock occurs only inside the Last branch.
    assert handler.count("st.LastTickUtc = tickUtc;") == 1
    assert "tickUtc >= st.BidUtc" in handler
    assert "tickUtc >= st.AskUtc" in handler
    assert "MD_HANDLER_FAILED" in handler

    fire_start = _CS.index("private void FireHeartbeats()")
    fire_end = _CS.index("private string ResolveProvider", fire_start)
    fire = _CS[fire_start:fire_end]
    for field in (
        '["bid"]', '["ask"]', '["bid_utc"]', '["ask_utc"]',
        '["quote_count"]', '["quote_snapshot_ok"]',
        '["last_tick_utc"]', '["tick_count"]', '["provider"]',
    ):
        assert field in fire
    assert "st.Bid <= st.Ask" in fire
    assert "IsPositiveFinite(st.Bid)" in fire
    assert "IsPositiveFinite(st.Ask)" in fire


def test_key_value_pair_enumeration_uses_reflection():
    # The dictionary enumeration must use typeof(KeyValuePair<,>)
    # generic type definition for safe reflection.
    assert "typeof(KeyValuePair<,>)" in _CS
    assert "GetGenericTypeDefinition" in _CS


def test_reflection_shape_errors_fail_closed_even_when_another_owner_matches():
    # A missing/invalid MarketDataStreams member on any candidate connection
    # makes the whole attribution unknown rather than trusting a partial scan.
    assert "TryGetMarketDataStreams" in _CS
    assert "reflectionError = true" in _CS
    assert "if (reflectionFailed)" in _CS
    assert "RESOLVE_PROVIDER_REFLECTION_FAILED" in _CS


def test_every_eligible_heartbeat_schedules_a_post_without_backpressure_drops():
    # Every row with a liveness clock must enter the captured post batch. The
    # batch is sent sequentially off NT's timer thread so the addon's fleet-wide
    # 15-second cadence cannot overflow the webhook telemetry lane (#1977).
    fire_start = _CS.index("private void FireHeartbeats()")
    fire_end = _CS.index("private string ResolveProvider", fire_start)
    fire = _CS[fire_start:fire_end]

    guard = fire.index("Interlocked.CompareExchange(ref _heartbeatBatchInFlight, 1, 0)")
    snapshot = fire.index("lock (_tickLock)")
    assert guard < snapshot
    assert "HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true" in fire
    assert "if (st.LastTickUtc == DateTime.MinValue)" in fire
    assert "posts.Add(new KeyValuePair<string, string>(full, payload));" in fire
    assert "Task.Run(async () =>" in fire
    assert "foreach (var post in posts)" in fire
    assert "await PostHeartbeatAsync(post.Value, post.Key, startMs).ConfigureAwait(false);" in fire
    assert "scheduled={posts.Count}" in fire
    assert "Interlocked.Exchange(ref _heartbeatBatchInFlight, 0);" in fire
    assert "if (!handedOff)" in fire
    assert "SemaphoreSlim" not in _CS
    assert "_postSlots" not in _CS
    assert "HEARTBEAT_DROPPED_BACKPRESSURE" not in _CS
    assert "using (var content = new StringContent" in _CS
    assert "using (var response = await _http.PostAsync" in _CS


def test_non_success_heartbeat_response_retries_then_fails_loudly():
    """#1977: HTTP 503 is not a successful heartbeat receipt."""
    post_start = _CS.index("private async Task PostHeartbeatAsync")
    post_end = _CS.index("// ── Helpers", post_start)
    post = _CS[post_start:post_end]

    assert post.count("response.EnsureSuccessStatusCode();") == 2
    assert "HEARTBEAT_POST_RETRY" in post
    assert "HEARTBEAT_POST_FAILED" in post
    assert post.index("response.EnsureSuccessStatusCode();") < post.index("HEARTBEAT_POSTED instrument=")
