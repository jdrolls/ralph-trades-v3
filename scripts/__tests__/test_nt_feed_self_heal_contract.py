"""Static wiring contract for the #2115 v2 IBKR feed self-heal adapter.

The decision logic (RalphFeedSelfHeal.HealCore) is covered by executable unit
tests in nt_feed_self_heal_core.test.sh. NinjaScript itself only compiles on the
Windows host, so these tests pin the adapter invariants that make the core's
guarantees true in the shipped AddOn:

* one owner: the only Disconnect/Connect call sites are driven by HealCore.Step;
* the reconnect obligation is persisted BEFORE Disconnect, and a failed write
  leaves the connection untouched;
* termination never calls a connection API;
* the watchdog runs (and resumes an obligation) even without the webhook token;
* the core stays NT-free.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
CS = (ROOT / "services/nt-webhook/RalphTickHeartbeatExporter.cs").read_text(encoding="utf-8")
CORE = CS.split("// ===== FEED_SELF_HEAL_CORE_BEGIN =====", 1)[1].split("// ===== FEED_SELF_HEAL_CORE_END =====", 1)[0]
ADDON = CS.split("// ===== FEED_SELF_HEAL_CORE_BEGIN =====", 1)[0]


def _code_only(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def _method(signature_fragment: str, source: str = ADDON) -> str:
    start = source.index(signature_fragment)
    open_brace = source.index("{", source.index(")", start))
    depth = 0
    for i in range(open_brace, len(source)):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace:i + 1]
    raise AssertionError(f"unterminated method {signature_fragment}")


CODE = _code_only(ADDON)


def test_single_disconnect_and_connect_call_sites():
    assert len(re.findall(r"\.Disconnect\(\)", CODE)) == 1
    assert len(re.findall(r"Connection\.Connect\(", CODE)) == 1
    assert ".Disconnect()" in _code_only(_method("private void StartHeal("))
    assert "Connection.Connect(options)" in _code_only(_method("private void ConnectObligationTarget("))


def test_actions_are_driven_only_by_core_step():
    body = _code_only(_method("private void EvaluateFeedSelfHeal()"))
    assert body.count("RalphFeedSelfHeal.HealCore.Step(") == 1
    step = body.index("RalphFeedSelfHeal.HealCore.Step(")
    assert body.index("HealAction.PersistAndDisconnect") > step
    assert body.index("StartHeal(") > step
    assert body.index("HealAction.Connect") > step
    assert body.index("ConnectObligationTarget(") > step


def test_obligation_is_persisted_before_disconnect_and_failure_leaves_connection_untouched():
    body = _code_only(_method("private void StartHeal("))
    write = body.index("WriteFeedSelfHealState()")
    disconnect = body.index(".Disconnect()")
    assert write < disconnect
    guard = body.split("WriteFeedSelfHealState()", 1)[1].split(".Disconnect()", 1)[0]
    assert "_healMemory = before;" in guard and "return;" in guard
    assert "connection_untouched=true" in _method("private void StartHeal(")


def test_state_write_is_atomic_and_never_overwrites_unreadable_state():
    body = _code_only(_method("private bool WriteFeedSelfHealState()"))
    assert body.index("if (!_healStateReadable)") < body.index("FileMode.CreateNew")
    assert "File.Replace(temp, path, null)" in body and "File.Move(temp, path)" in body


def test_unreadable_state_disables_new_heals_and_is_critical():
    body = _method("private bool LoadFeedSelfHealState()")
    assert "_healStateReadable = false;" in body
    assert "FEED_SELF_HEAL_STATE_UNREADABLE_CRITICAL" in body


def test_termination_never_calls_a_connection_api():
    terminated = _code_only(ADDON.split("else if (State == State.Terminated)", 1)[1].split("// ── Account subscription", 1)[0])
    assert "Disconnect(" not in terminated and "Connect(" not in terminated
    assert "_isTerminating = true;" in terminated


def test_watchdog_and_obligation_run_without_the_webhook_token():
    configure = _code_only(ADDON.split("else if (State == State.Configure)", 1)[1].split("else if (State == State.Active)", 1)[0])
    token = configure.index("ReadUserAuthToken()")
    assert configure.index("LoadFeedSelfHealState();") < token
    assert configure.index("_heartbeatTimer = new Timer(") < token
    tick = _code_only(_method("private void SafeFireHeartbeats()"))
    assert tick.index("EvaluateFeedSelfHeal();") < tick.index("if (!_configured)") < tick.index("FireHeartbeats();")


def test_connect_targets_only_ibkr_options_by_exact_name():
    body = _code_only(_method("private ConnectOptions ResolveConnectOptions("))
    assert "NinjaTrader.Core.Globals.ConnectOptions" in body
    assert "Provider.InteractiveBrokers" in body
    assert "if (count == 1)" in body
    target = _code_only(_method("private static void ObserveTarget("))
    assert "Provider.InteractiveBrokers" in target


def test_detection_counts_only_ibkr_in_session_active_fronts_with_known_arrival():
    body = _code_only(_method("private Connection ObserveDetection("))
    assert "snapshot.LastArrivalMono < 0" in body
    assert "IsActiveFrontInstrument(snapshot)" in body
    assert "FEED_SELF_HEAL_PROVIDERS.Contains(provider)" in body
    assert "IsInSessionForDeadFeedWindow(snapshot)" in body
    assert "HealCore.LargestCluster(" in body
    assert "HealCore.DetectionHolds(" in body


def test_session_window_is_one_contiguous_session_with_fresh_iterators():
    body = _code_only(_method("private static bool IsInSessionForWindow("))
    assert body.count("new SessionIterator(tradingHours)") == 2
    assert "GetNextSession(windowStartLocal, true)" in body
    assert "ActualSessionBegin <= windowStartLocal" in body
    assert "ActualSessionEnd > nowLocal" in body
    assert "_sessionIterator" not in CS


def test_self_heal_events_are_persisted_outside_the_output_tab():
    body = _method("private static void LogHealEvent(")
    assert "FeedSelfHealEventLogPath()" in body and "File.AppendAllText" in body
    assert "1024 * 1024" in body  # bounded


def test_core_is_nt_free_and_clock_free():
    core = _code_only(CORE)
    assert not re.search(r"NinjaTrader\.(Cbi|Data|Core|Code|Gui)|SessionIterator|File\.|DateTime\.(Now|UtcNow)", core)
    assert "namespace NinjaTrader.NinjaScript.AddOns.RalphFeedSelfHeal" in CORE


def test_old_state_machine_is_gone():
    for symbol in ("NextHealState", "AbortFeedSelfHealForTermination", "FailInFlightFeedSelfHealClosed",
                   "_healInFlight", "FEED_SELF_HEAL_CLOCK", "FeedSelfHealPhase"):
        assert symbol not in CS, symbol


def test_unreadable_state_pauses_all_action_and_is_retried_every_tick():
    body = _code_only(_method("private void EvaluateFeedSelfHeal()"))
    guard = body.index("if (!_healStateReadable && !LoadFeedSelfHealState())")
    assert guard < body.index("RalphFeedSelfHeal.HealCore.Step(")
    assert "return;" in body[guard:guard + 120]
    load = _method("private bool LoadFeedSelfHealState()")
    assert "retry=every_tick" in load and "TimeSpan.FromHours(1)" in load


def test_failed_state_writes_stay_dirty_and_are_retried_before_step():
    body = _code_only(_method("private void EvaluateFeedSelfHeal()"))
    retry = body.index("if (_healStateDirty && WriteFeedSelfHealState())")
    assert retry < body.index("RalphFeedSelfHeal.HealCore.Step(")
    assert "_healStateDirty = !WriteFeedSelfHealState();" in body


def test_durations_use_a_monotonic_clock():
    assert "Stopwatch FEED_SELF_HEAL_MONO = Stopwatch.StartNew();" in CS
    body = _code_only(_method("private void EvaluateFeedSelfHeal()"))
    assert "MonoSeconds = FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds" in body
    core = _code_only(CORE)
    assert "PhaseStartedUtc" not in core and "LastConnectUtc" not in core


def test_state_io_never_probes_with_file_exists():
    load = _code_only(_method("private bool LoadFeedSelfHealState()"))
    write = _code_only(_method("private bool WriteFeedSelfHealState()"))
    assert "File.Exists" not in load and "File.Exists" not in write
    # Only genuine absence means fresh state; other errors fall to the unreadable path.
    assert "catch (FileNotFoundException) { json = null; }" in load
    assert "catch (DirectoryNotFoundException) { json = null; }" in load
    assert "catch (FileNotFoundException) { File.Move(temp, path); }" in write


def test_startup_grace_uses_the_monotonic_clock():
    assert "_healStartupUtc" not in CS
    body = _code_only(_method("private void EvaluateFeedSelfHeal()"))
    assert "FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds - _healStartupMono" in body


def test_self_heal_ages_and_verification_use_monotonic_arrivals():
    handler = _code_only(_method("private void OnMarketData("))
    assert "st.LastArrivalMono = FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds;" in handler
    detect = _code_only(_method("private Connection ObserveDetection("))
    assert "nowMono - instrument.LastArrivalMono" in detect
    assert "LastMarketDataArrivalUtc" not in detect
    verify = _code_only(_method("private void ObserveVerification("))
    assert "snapshot.LastArrivalMono > greenSinceMono" in verify
    assert "LastMarketDataArrivalUtc" not in verify


def test_state_read_is_size_bounded():
    assert "private const int FEED_SELF_HEAL_STATE_MAX_BYTES = 64 * 1024;" in CS
    load = _code_only(_method("private bool LoadFeedSelfHealState()"))
    assert "ReadBoundedStateText(path)" in load and "File.ReadAllText" not in load


def test_state_write_uses_unique_create_new_temp_and_refuses_reparse_dirs():
    write = _code_only(_method("private bool WriteFeedSelfHealState()"))
    assert 'Guid.NewGuid().ToString("N")' in write
    assert "FileMode.CreateNew" in write
    assert write.index("FeedSelfHealDirectoryIsSafe()") < write.index("FileMode.CreateNew")
    assert "FileAttributes.ReparsePoint" in _method("private static bool FeedSelfHealDirectoryIsSafe()")


def test_persisted_and_detected_connection_names_are_validated():
    assert "IsSafeConnectionName(name)" in _code_only(_method("private bool LoadFeedSelfHealState()"))
    assert "!IsSafeConnectionName(key)" in _code_only(_method("private Connection ObserveDetection("))


def test_compile_check_passes_file_names_as_arguments_not_shell_text():
    script = (ROOT / "scripts/nt_addon_compile_check.sh").read_text(encoding="utf-8")
    assert '_ "${names[@]}"' in script and '-- "$@"' in script
    assert "${names[*]}\"" not in script.split("docker run", 1)[1].split("else", 1)[0]


def test_state_and_event_log_files_refuse_reparse_points():
    read = _code_only(_method("private static string ReadBoundedStateText("))
    assert read.index("IsReparsePoint(FeedSelfHealDirectory())") < read.index("new FileStream(")
    assert read.index("IsReparsePoint(path)") < read.index("new FileStream(")
    log = _code_only(_method("private static void LogHealEvent("))
    assert log.index("IsReparsePoint(path)") < log.index("File.AppendAllText")


def test_loaded_checker_markers_remain_present():
    for marker in ("HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true",
                   "HEARTBEAT_POSTED", "RALPH_NT_WEBHOOK_TOKEN", "heartbeat-config-"):
        assert marker in CS
    assert 'private const string ADDON_VERSION = "v2026-10-09-issue2115-feed-self-heal-v2";' in CS


def test_tracked_roots_refresh_still_runs_only_with_the_webhook_token():
    tick = _code_only(_method("private void SafeFireHeartbeats()"))
    assert tick.index("if (!_configured)") < tick.index("MaybeRefreshTrackedRoots();") < tick.index("FireHeartbeats();")
    assert "private static double MonotonicSeconds()" in CS
