"""Static contract for the RalphTickHeartbeatExporter IBKR feed self-heal (#2115).

NinjaScript only compiles on the Windows host, so these tests pin the
state-machine invariants in the source itself. Round 5 review findings:

1. CONNECTING could livelock while a matching connection stayed Connecting (or
   Connected without price): attempts never advanced and _healInFlight stayed set.
2. SessionIterator is forward-only: one cached iterator was queried at `now` and
   then at `now - 10m`.
3. Termination during VERIFYING returned before applying the Idle transition, so
   _healInFlight was never cleared.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
CS = (ROOT / "services/nt-webhook/RalphTickHeartbeatExporter.cs").read_text(encoding="utf-8")


def _method(signature_fragment: str) -> str:
    """Return the body of the first method whose declaration contains the fragment."""
    start = CS.index(signature_fragment)
    open_brace = CS.index("{", CS.index(")", start))
    depth = 0
    for i in range(open_brace, len(CS)):
        if CS[i] == "{":
            depth += 1
        elif CS[i] == "}":
            depth -= 1
            if depth == 0:
                return CS[open_brace:i + 1]
    raise AssertionError(f"unterminated method {signature_fragment}")


def _seconds(name: str) -> float:
    m = re.search(rf"{name} = TimeSpan\.From(Seconds|Minutes)\((\d+)\)", CS)
    assert m, name
    return float(m.group(2)) * (60 if m.group(1) == "Minutes" else 1)


def _code_only(body: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in body.splitlines())


def _next() -> str:
    return _code_only(_method("private static FeedSelfHealTransition NextHealState("))


def _advance_core() -> str:
    return _code_only(_method("private void AdvanceFeedSelfHealStateCore("))


# ── Finding 1: every in-flight phase is time-bounded ───────────────────────────

def test_connecting_timeout_with_active_matching_connection_consumes_an_attempt():
    NEXT = _next()
    connecting = NEXT.split("state == FeedSelfHealPhase.Connecting", 1)[1].split(
        "state == FeedSelfHealPhase.Verifying", 1)[0]
    timeout = connecting.split("phaseElapsedSeconds >= FEED_SELF_HEAL_CONNECT_TIMEOUT.TotalSeconds", 1)[1]
    assert "attempts >= FEED_SELF_HEAL_MAX_CONNECT_ATTEMPTS" in timeout
    assert "FeedSelfHealAction.ReconnectFailedCritical" in timeout
    # Both the dispatching and the non-dispatching branch advance attempts.
    no_match = timeout.split("else if (!matchingConnectionActive)", 1)[1].split("else", 1)
    assert "FeedSelfHealAction.Connect;" in no_match[0]
    assert "result.NextAttempts = attempts + 1;" in no_match[0]
    still_active = no_match[1]
    assert "FeedSelfHealAction.ConnectAttemptTimedOut" in still_active
    assert "result.NextAttempts = attempts + 1;" in still_active
    assert "FeedSelfHealAction.Connect;" not in still_active


def test_whole_recovery_has_a_monotonic_deadline_backstop():
    NEXT = _next()
    assert "private const int FEED_SELF_HEAL_MAX_CONNECT_ATTEMPTS = 4;" in CS
    assert "Stopwatch FEED_SELF_HEAL_CLOCK = Stopwatch.StartNew();" in CS
    backstop = NEXT.split("totalElapsedSeconds >= FEED_SELF_HEAL_MAX_DURATION.TotalSeconds", 1)[1][:250]
    assert "FeedSelfHealPhase.Stuck" in backstop and "HealDeadlineCritical" in backstop
    # Termination is evaluated before the backstop, the backstop before phase logic.
    assert NEXT.index("if (isTerminating)") < NEXT.index("FEED_SELF_HEAL_MAX_DURATION") < NEXT.index(
        "state == FeedSelfHealPhase.Disconnecting")
    # The backstop exceeds the sum of the per-phase bounds, so it never pre-empts
    # a healthy recovery, yet still bounds a pathological one.
    worst = (_seconds("FEED_SELF_HEAL_DISCONNECT_TIMEOUT")
             + 4 * _seconds("FEED_SELF_HEAL_CONNECT_TIMEOUT")
             + _seconds("FEED_SELF_HEAL_INEFFECTIVE_CHECK_DELAY"))
    assert worst < _seconds("FEED_SELF_HEAL_MAX_DURATION") <= 3600


def test_deadlines_use_monotonic_elapsed_not_wall_clock_subtraction():
    ADVANCE_CORE = _advance_core()
    assert "double nowMono = MonotonicSeconds();" in ADVANCE_CORE
    assert "nowMono - phaseStartedMono" in ADVANCE_CORE
    assert "nowMono - healStartedMono" in ADVANCE_CORE
    assert "nowUtc - startedUtc" not in ADVANCE_CORE
    start = _code_only(_method("private void EvaluateIdleFeedSelfHeal("))
    assert "_healStartedMono = _healPhaseStartedMono;" in start


def test_status_read_failure_while_connecting_never_authorizes_connect():
    ADVANCE_CORE = _advance_core()
    catch = ADVANCE_CORE.split("catch (Exception ex)", 1)[1].split("double nowMono", 1)[0]
    assert "matchingActive = true;" in catch


def test_first_connect_after_disconnect_uses_the_matching_connection_guard():
    # Round 6: Disconnected -> Connecting must not dispatch Connect when a
    # matching IBKR connection is already active (no first-attempt double dispatch).
    ADVANCE_CORE = _advance_core()
    disc_read = ADVANCE_CORE.split("if (phase == FeedSelfHealPhase.Disconnecting && connection != null)", 1)[1].split(
        "else if (phase == FeedSelfHealPhase.Connecting)", 1)[0]
    assert disc_read.index("status = connection.Status;") < disc_read.index(
        "if (status == ConnectionStatus.Disconnected)") < disc_read.index(
        "ReadMatchingConnectionStatus(options,")
    assert "out matchingActive);" in disc_read
    # A failed read while Disconnecting fails closed (treated as active).
    catch = ADVANCE_CORE.split("catch (Exception ex)", 1)[1].split("double nowMono", 1)[0]
    assert "else if (phase == FeedSelfHealPhase.Disconnecting)" in catch
    assert catch.count("matchingActive = true;") == 2

    NEXT = _next()
    disc = NEXT.split("else if (state == FeedSelfHealPhase.Disconnecting)", 1)[1].split(
        "else if (state == FeedSelfHealPhase.Connecting)", 1)[0]
    observed = disc.split("if (status == ConnectionStatus.Disconnected)", 1)[1].split("else if", 1)[0]
    assert "result.NextPhase = FeedSelfHealPhase.Connecting;" in observed
    assert "result.NextAttempts = 1;" in observed
    assert re.search(r"result\.Action = matchingConnectionActive\s*\?\s*FeedSelfHealAction\.ConnectSuppressedMatchingActive"
                     r"\s*:\s*FeedSelfHealAction\.Connect;", observed)
    # The suppressed action never reaches the single Connection.Connect site.
    suppressed = ADVANCE_CORE.split("if (transition.Action == FeedSelfHealAction.ConnectSuppressedMatchingActive)", 1)[1].split(
        "else if", 1)[0]
    assert "Connection.Connect(" not in suppressed and "FEED_SELF_HEAL_CONNECT_SUPPRESSED" in suppressed


def test_any_non_disconnected_matching_connection_blocks_duplicate_connect():
    body = _code_only(_method("private static void ReadMatchingConnectionStatus("))
    assert "if (candidateStatus != ConnectionStatus.Disconnected)" in body
    assert "active = true;" in body


# ── Finding 2: SessionIterator is never reused across queries ──────────────────

def test_session_eligibility_uses_a_fresh_iterator_per_query_oldest_first():
    assert "_sessionIterators" not in CS and "_sessionIteratorLock" not in CS
    wrapper = _code_only(_method("private static bool IsInSessionForDeadFeedWindow("))
    assert "return IsInSessionForWindow(snapshot, DEAD_FEED_THRESHOLD);" in wrapper
    body = _code_only(_method("private static bool IsInSessionForWindow("))
    assert body.count("new SessionIterator(tradingHours)") == 2
    assert body.count(".IsInSession(") == 2
    old = body.index("windowStartIterator.IsInSession(windowStartLocal, false, true)")
    now = body.index("nowIterator.IsInSession(nowLocal, false, true)")
    assert old < now
    # The "now" iterator is constructed only after the older query finished.
    assert old < body.index("SessionIterator nowIterator = new SessionIterator(tradingHours);")
    assert "DateTime windowStartLocal = nowLocal - window;" in body


# ── Finding 3 + self-audit: _healInFlight can never be orphaned ────────────────

def test_heal_phase_and_in_flight_have_a_single_writer():
    code = _code_only(CS)
    assert len(re.findall(r"\b_healInFlight\s*=(?!=)", code)) == 1
    assert len(re.findall(r"\b_feedSelfHealPhase\s*=(?!=)", code)) == 2  # declaration + writer
    writer = _code_only(_method("private void SetHealPhaseLocked("))
    assert "_healInFlight = IsHealInFlightPhase(next);" in writer
    assert "_healGeneration++;" in writer
    in_flight = _code_only(_method("private static bool IsHealInFlightPhase("))
    for phase in ("Disconnecting", "Connecting", "Verifying"):
        assert f"FeedSelfHealPhase.{phase}" in in_flight
    assert "Stuck" not in in_flight and "Idle" not in in_flight


def test_termination_aborts_every_in_flight_phase_including_verifying():
    NEXT = _next()
    ADVANCE_CORE = _advance_core()
    term = NEXT.split("if (isTerminating)", 1)[1].split("return result;", 1)[0]
    assert "IsHealInFlightPhase(state)" in term
    assert "FeedSelfHealPhase.Idle" in term and "FeedSelfHealAction.AbortedTerminating" in term
    # A phase-only change (no action) is still applied rather than dropped.
    early = ADVANCE_CORE.split("if (transition.Action == FeedSelfHealAction.None", 1)[1].split("return;", 1)[0]
    assert "transition.NextPhase == phase" in early and "transition.NextAttempts == attempts" in early


def test_terminated_state_clears_recovery_directly():
    terminated = CS.split("else if (State == State.Terminated)", 1)[1].split("Log(\"Terminated", 1)[0]
    assert "AbortFeedSelfHealForTermination();" in terminated
    # It runs before the heartbeat timer (the only evaluation source) is disposed.
    assert terminated.index("AbortFeedSelfHealForTermination();") < terminated.index("_heartbeatTimer?.Dispose();")
    abort = _code_only(_method("private void AbortFeedSelfHealForTermination("))
    assert "SetHealPhaseLocked(FeedSelfHealPhase.Idle" in abort
    assert "Connect(" not in abort and "Disconnect(" not in abort


def test_exceptions_fail_closed_out_of_in_flight():
    advance = _code_only(_method("private void AdvanceFeedSelfHealState("))
    assert "AdvanceFeedSelfHealStateCore(nowUtc, snapshots);" in advance
    assert "FailInFlightFeedSelfHealClosed(\"advance_exception\");" in advance
    watchdog = _code_only(_method("private void SafeFireHeartbeats("))
    assert "FailInFlightFeedSelfHealClosed(\"watchdog_exception\");" in watchdog
    fail = _code_only(_method("private void FailInFlightFeedSelfHealClosed("))
    assert "if (IsHealInFlightPhase(phase))" in fail
    assert "SetHealPhaseLocked(FeedSelfHealPhase.Stuck" in fail


def test_transition_applies_only_to_the_phase_instance_it_read():
    ADVANCE_CORE = _advance_core()
    apply = ADVANCE_CORE.split("lock (_feedSelfHealLock)", 2)[2].split("if (transition.Action == FeedSelfHealAction.Connect)", 1)[0]
    assert "_feedSelfHealPhase != phase || _healGeneration != generation" in apply
    assert "SetHealPhaseLocked(transition.NextPhase, nowUtc);" in apply


def test_connect_and_disconnect_each_have_exactly_one_guarded_dispatch_site():
    ADVANCE_CORE = _advance_core()
    code = _code_only(CS)
    assert code.count("Connection.Connect(") == 1
    assert code.count(".Disconnect()") == 1
    connect = ADVANCE_CORE.split("if (transition.Action == FeedSelfHealAction.Connect)", 1)[1].split(
        "else if (transition.Action == FeedSelfHealAction.ConnectAttemptTimedOut)", 1)[0]
    assert connect.index("if (_isTerminating)") < connect.index("Connection.Connect(options)")
    start = _code_only(_method("private void EvaluateIdleFeedSelfHeal("))
    gate = start.split("_consecutiveSuspectEvaluations < FEED_SELF_HEAL_REQUIRED_EVALUATIONS", 1)[1].split("return;", 1)[0]
    assert "_healInFlight" in gate
    assert "_feedSelfHealPhase != FeedSelfHealPhase.Idle" in gate
    assert "_isTerminating" in gate


def test_loaded_checker_markers_remain_present():
    for marker in ("HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true",
                   "HEARTBEAT_POSTED", "RALPH_NT_WEBHOOK_TOKEN", "heartbeat-config-"):
        assert marker in CS
    assert 'private const string ADDON_VERSION = "v2026-10-09-tracked-roots";' in CS
