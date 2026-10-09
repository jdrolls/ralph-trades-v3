"""Static contract: RalphTickHeartbeatExporter seeds current front contracts.

2026-10-08 prod: SEED_INSTRUMENTS was a hardcoded list of mostly expired SEP26
contracts. After an NT restart only GC/MGC were hooked (tracked=16 scheduled=2),
the executor's stale-tick gate saw every other front as frozen, and the fleet
freeze gate (#2115 A) would block entries, so no order could ever hook them.
"""
from datetime import date
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
CS = (ROOT / "services/nt-webhook/RalphTickHeartbeatExporter.cs").read_text(encoding="utf-8")

# Roots the executor trades (2026-10-09).
TRADED_ROOTS = {
    "CL", "ES", "GC", "HG", "M2K", "MCL", "MES", "MGC", "MNQ", "MYM", "NG",
    "NQ", "PL", "QM", "RTY", "SI", "UB", "YM", "ZB", "ZF", "ZS",
    # 2026-10-09: ZT bench seats enabled with no seed -> roll_mismatch (#2156).
    "ZT",
}


def _array(name: str) -> list:
    start = CS.index(f"private static readonly string[] {name} = new string[]")
    body = CS[start:CS.index("};", start)]
    return re.findall(r'"([^"]+)"', body)


def _method(fragment: str) -> str:
    start = CS.index(fragment)
    i = CS.index("{", CS.index(")", start))
    depth = 0
    for j in range(i, len(CS)):
        depth += {"{": 1, "}": -1}.get(CS[j], 0)
        if depth == 0:
            return CS[i:j + 1]
    raise AssertionError(fragment)


def test_hardcoded_expired_seed_list_is_gone():
    assert "SEED_INSTRUMENTS" not in CS
    assert not re.search(r'"[A-Z0-9]+ (JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\d\d"', CS)


def test_all_traded_roots_are_seeded():
    roots = _array("SEED_ROOTS")
    assert len(roots) == len(set(roots))
    assert set(roots) == TRADED_ROOTS


def test_fallback_covers_every_root_once_in_nt_fullname_form():
    fallbacks = _array("FALLBACK_FRONT_CONTRACTS")
    for name in fallbacks:
        assert re.fullmatch(r"[A-Z0-9]+ \d\d-\d\d", name), name
    assert sorted(n.split(" ")[0] for n in fallbacks) == sorted(TRADED_ROOTS)


# Fixed reference date: the static fallbacks are a snapshot of the contracts
# traded when they were written. Runtime skips aged fallbacks and resolves the
# current front (test_runtime_never_hooks_an_expired_fallback), so comparing
# against date.today() would only turn this test red after a normal roll.
FALLBACK_SNAPSHOT_DATE = date(2026, 10, 9)


def test_no_seed_was_expired_when_written():
    today = FALLBACK_SNAPSHOT_DATE
    for name in _array("FALLBACK_FRONT_CONTRACTS"):
        month, year = (int(x) for x in name.split(" ")[1].split("-"))
        assert (2000 + year, month) >= (today.year, today.month), f"{name} is expired"


def test_runtime_never_hooks_an_expired_fallback():
    # #2156 item 5 (Sol low on #2154): a month comparison hooked a fallback
    # between its last trading day and month end. NT rolls before the last
    # trading day, so the fallback is live only if it is not before NT's front.
    body = _method("private void EnsureFrontContractSeeds(")
    assert "DateTime currentMonth = new DateTime(now.Year, now.Month, 1);" in body
    assert "fallback.Expiry >= currentMonth" not in body
    guard = body.index("bool fallbackLive = frontExpiry != DateTime.MinValue")
    rule = body[guard:body.index(";", guard)]
    assert "? anchor.Expiry >= frontExpiry" in rule
    # Coarse month check survives ONLY as the no-rollover-data degraded path.
    assert ": anchor.Expiry >= currentMonth" in rule
    hook = body.index("if (fallbackLive)", guard)
    assert body.index("TrySubscribeInstrument(anchor);", hook) > hook
    assert body.count("TrySubscribeInstrument(anchor);") == 1
    # The fallback hook is reachable only for roots that HAVE a static fallback.
    assert body.index("if (fallbackName != null)") < guard
    # frontExpiry is only set from a usable rollover answer.
    assert "nextExpiry != DateTime.MinValue && nextExpiry >= currentMonth" in body
    assert "frontExpiry = nextExpiry;" in body


def test_front_is_resolved_through_the_rollover_table():
    body = _method("private void EnsureFrontContractSeeds(")
    assert "anchor.MasterInstrument.GetNextExpiry(now)" in body
    assert 'frontExpiry.ToString("MM-yy", CultureInfo.InvariantCulture)' in body
    assert "Instrument front = Instrument.GetInstrument(frontName);" in body
    assert "TrySubscribeInstrument(front);" in body
    # Per-root failures log and continue; they never abort the loop.
    assert body.count("LogSeedFailureOnce(") >= 5
    assert "continue;" in body and "return" not in body
    assert body.count("catch (Exception ex)") == 2


def test_front_resolution_runs_at_startup_and_on_every_heartbeat_tick():
    active = CS.split("else if (State == State.Active)", 1)[1].split("else if (State == State.Terminated)", 1)[0]
    assert "EnsureFrontContractSeeds();" in active
    tick = _method("private void SafeFireHeartbeats(")
    dispatch = tick.split("MainThreadDispatcher.InvokeAsync(", 1)[1]
    assert dispatch.index("EnsureFrontContractSeeds();") < dispatch.index("EvaluateFeedSelfHeal();")
    seed_try = dispatch.split("EnsureFrontContractSeeds();", 1)[0]
    # Not gated on the self-heal kill switch.
    assert "_feedSelfHealEnabled" not in seed_try
    assert "MD_FRONT_SEED_TICK_FAILED" in dispatch


def test_subscription_dedups_so_per_tick_resolution_is_cheap():
    body = _method("private void TrySubscribeInstrument(Instrument inst)")
    assert "if (!_mdSubscribed.Add(full))" in body


# ── #2156 item 8: config-driven root list via GET /tracked_roots ──────────


def test_tracked_roots_uses_the_heartbeat_host_and_bearer_client():
    assert 'TRACKED_ROOTS_PRIMARY  = "http://ralph-live:8900/tracked_roots"' in CS
    assert 'TRACKED_ROOTS_FALLBACK = "http://100.92.182.40:8900/tracked_roots"' in CS
    fetch = _method("private async Task<bool> FetchTrackedRootsAsync(")
    # Same HttpClient that carries the Bearer header for /tick_heartbeat.
    assert "HttpClient http = _http;" in fetch
    assert "new CancellationTokenSource(TRACKED_ROOTS_TIMEOUT)" in fetch
    assert "http.GetAsync(url, cts.Token)" in fetch
    assert "response.EnsureSuccessStatusCode();" in fetch
    assert "TimeSpan.FromSeconds(5)" in CS.split("TRACKED_ROOTS_TIMEOUT =", 1)[1].split(";", 1)[0]
    assert "TimeSpan.FromMinutes(15)" in CS.split("TRACKED_ROOTS_REFRESH_INTERVAL =", 1)[1].split(";", 1)[0]


def test_tracked_roots_fetch_is_off_the_main_thread_and_single_flight():
    body = _method("private void MaybeRefreshTrackedRoots(")
    assert "Interlocked.CompareExchange(ref _trackedRootsFetchInFlight, 1, 0) != 0" in body
    assert "Task.Run(async () =>" in body
    assert "MainThreadDispatcher" not in body
    assert "Interlocked.Exchange(ref _trackedRootsFetchInFlight, 0);" in body
    # Kicked at Active and on every heartbeat tick from the timer thread, NOT
    # inside the main-thread dispatcher callback.
    active = CS.split("else if (State == State.Active)", 1)[1].split("else if (State == State.Terminated)", 1)[0]
    assert "MaybeRefreshTrackedRoots();" in active
    tick = _method("private void SafeFireHeartbeats(")
    assert "MaybeRefreshTrackedRoots();" in tick
    dispatch = tick.split("MainThreadDispatcher.InvokeAsync(", 1)[1].split("});", 1)[0]
    assert "MaybeRefreshTrackedRoots" not in dispatch


def test_tracked_roots_failure_keeps_last_known_set_and_never_unhooks():
    fetch = _method("private async Task<bool> FetchTrackedRootsAsync(")
    # The last-known arrays are written in exactly one place: after a fully
    # valid parse.
    assert CS.count("_trackedRoots = roots;") == 1
    assert fetch.index("TryParseTrackedRoots(") < fetch.index("_trackedRoots = roots;")
    assert "kept_last_known=true" in fetch
    # Nothing in the tracked-roots path ever unhooks market data.
    for name in ("private void MaybeRefreshTrackedRoots(", "private async Task<bool> FetchTrackedRootsAsync(",
                 "private void HookTrackedContracts(", "private void EnsureFrontContractSeeds("):
        assert "MarketData.Update -=" not in _method(name)
    assert CS.count("MarketData.Update -= OnMarketData") == 1  # Terminate only


def test_tracked_roots_response_is_validated_all_or_nothing():
    body = _method("private static bool TryParseTrackedRoots(")
    assert 'TRACKED_ROOT_RE = new Regex("^[A-Z0-9]{1,4}\\\\z")' in CS
    assert 'TRACKED_CONTRACT_RE = new Regex("^([A-Z0-9]{1,4}) (0[1-9]|1[0-2])-[0-9]{2}\\\\z")' in CS
    assert "TRACKED_ROOT_RE.IsMatch(entry.root)" in body
    assert "m.Groups[1].Value != entry.root" in body
    assert "parsed.roots.Count > TRACKED_ROOTS_MAX" in body
    assert "body.Length > TRACKED_ROOTS_MAX_BODY_CHARS" in body
    # Each invalid branch rejects the whole response.
    assert body.count("return false;") >= 6
    assert "continue;" not in body


def test_tracked_roots_regexes_match_the_server_contract():
    # The same patterns, applied in Python, accept every real executor contract
    # and reject the shapes a corrupted response could carry.
    root_re = re.compile(r"^[A-Z0-9]{1,4}\Z")
    contract_re = re.compile(r"^([A-Z0-9]{1,4}) (0[1-9]|1[0-2])-[0-9]{2}\Z")
    for name in _array("FALLBACK_FRONT_CONTRACTS"):
        m = contract_re.match(name)
        assert m and root_re.match(m.group(1)), name
    for bad in ("ZT 13-26", "ZT DEC26", "ZT 12-26\n", "zt 12-26", "ZTXXX 12-26", "ZT  12-26", ""):
        assert not contract_re.match(bad), bad
    for bad in ("", "ZTXXX", "Z T", "ZT\n", "zt"):
        assert not root_re.match(bad), bad


def test_tracked_roots_union_with_seeds_and_hook_executor_contracts():
    body = _method("private void EnsureFrontContractSeeds(")
    assert "var roots = new List<string>(SEED_ROOTS);" in body
    assert "foreach (string tracked in trackedRoots)" in body
    assert "fallbackName ?? FindContractForRoot(trackedContracts, root)" in body
    # Same rollover-table front resolution for tracked roots as for seeds.
    assert body.count("GetNextExpiry(") == 1
    assert "HookTrackedContracts(trackedContracts);" in body
    hook = _method("private void HookTrackedContracts(")
    assert "TrySubscribeInstrument(inst);" in hook
    assert "LogSeedFailureOnce(" in hook
    # EnsureFrontContractSeeds runs on NT's main thread (dispatcher), so the
    # tracked hooks are added on the same thread as the seeded ones.
    tick = _method("private void SafeFireHeartbeats(")
    dispatch = tick.split("MainThreadDispatcher.InvokeAsync(", 1)[1]
    assert "EnsureFrontContractSeeds();" in dispatch


# ── #2156: all-dead self-heal branch (item-7 root cause) ──────────────────


def test_peer_branch_is_unchanged_and_all_dead_branch_is_stricter():
    peer = _method("private static bool ShouldSelfHeal(")
    assert "freshPeerCount > 0 &&" in peer and "hasFreshPeer &&" in peer
    assert "deadCount * 2 >= eligibleCount" in peer
    assert "nowUtc - oldestDeadArrivalUtc >= DEAD_FEED_THRESHOLD" in peer

    all_dead = _method("private static bool ShouldSelfHealAllDead(")
    for clause in (
        "connectionConnected &&",
        "priceConnected &&",
        "eligibleCount >= 3 &&",
        "deadCount == eligibleCount &&",
        "allDeadWindowEligibleCount == eligibleCount &&",
        "nowUtc - freshestDeadArrivalUtc >= ALL_DEAD_FEED_THRESHOLD",
        "consecutiveSuspectEvaluations >= FEED_SELF_HEAL_REQUIRED_EVALUATIONS",
    ):
        assert clause in all_dead, clause
    assert "freshPeer" not in all_dead
    assert "oldestDeadArrivalUtc" not in all_dead  # Sol r1: freshest, not oldest
    assert "ALL_DEAD_FEED_THRESHOLD = TimeSpan.FromTicks(DEAD_FEED_THRESHOLD.Ticks * 2)" in CS


def test_all_dead_branch_shares_every_existing_safety_and_logs_its_trigger():
    idle = _method("private void EvaluateIdleFeedSelfHeal(")
    assert idle.index("ShouldSelfHeal(") < idle.index("ShouldSelfHealAllDead(")
    assert 'trigger = "peer";' in idle and 'trigger = "all_dead";' in idle
    assert "bool condition = trigger != null;" in idle
    # One shared gate after the decision: cap, lockout, single flight, termination.
    gate = idle.split("bool condition = trigger != null;", 1)[1]
    assert "_healsToday >= FEED_SELF_HEAL_MAX_RECONNECTS_PER_UTC_DAY" in gate
    assert "_ineffectiveLockoutUtcDay == nowUtc.Date" in gate
    assert "_healInFlight" in gate and "_isTerminating" in gate
    assert "_consecutiveSuspectEvaluations < FEED_SELF_HEAL_REQUIRED_EVALUATIONS" in gate
    assert "FEED_SELF_HEAL_RECONNECT provider=IBKR trigger={trigger}" in gate
    # Eligibility (session + no-arrival UNKNOWN) is computed once, before both rules.
    assert idle.index("IsInSessionForDeadFeedWindow(instrument)") < idle.index("ShouldSelfHeal(")
    # The all-dead rule gets session coverage across its own longer window and
    # is fed the freshest dead arrival.
    assert "IsInSessionForWindow(instrument, ALL_DEAD_FEED_THRESHOLD)" in idle
    assert "if (arrival > freshestDead) freshestDead = arrival;" in idle
    assert "ShouldSelfHealAllDead(nowUtc, freshestDead," in idle
    assert "allDeadWindowEligibleCount," in idle


DEAD = 10 * 60  # DEAD_FEED_THRESHOLD seconds
ALL_DEAD = 2 * DEAD
REQUIRED = 2


def _all_dead_mirror(freshest_dead_age, connected, price, dead, eligible, evals=REQUIRED,
                     window_eligible=None):
    """Python mirror of ShouldSelfHealAllDead, pinned by the clause test above."""
    window_eligible = eligible if window_eligible is None else window_eligible
    return (connected and price and eligible >= 3 and dead == eligible
            and window_eligible == eligible
            and freshest_dead_age is not None and freshest_dead_age >= ALL_DEAD
            and evals >= REQUIRED)


def _all_dead_from_ages(ages, **kw):
    """Feed the mirror the way EvaluateIdleFeedSelfHeal does: freshest dead age."""
    dead_ages = [a for a in ages if a >= DEAD]
    freshest = min(dead_ages) if dead_ages else None
    return _all_dead_mirror(freshest, True, True, len(dead_ages), len(ages), **kw)


def _peer_mirror(oldest_dead_age, freshest_peer_age, connected, price, dead, eligible, fresh, evals=REQUIRED):
    """Python mirror of ShouldSelfHeal (unchanged peer branch)."""
    return (connected and price and dead >= 3 and eligible > 0 and dead * 2 >= eligible
            and fresh > 0 and oldest_dead_age is not None and oldest_dead_age >= DEAD
            and freshest_peer_age is not None and freshest_peer_age <= 120
            and evals >= REQUIRED)


def test_all_dead_fires_at_three_of_three_past_twice_the_threshold():
    assert _all_dead_mirror(ALL_DEAD, True, True, 3, 3)
    # The peer branch alone could never have healed this: there is no fresh peer.
    assert not _peer_mirror(ALL_DEAD, None, True, True, 3, 3, 0)


def test_all_dead_does_not_fire_with_only_two_eligible():
    assert not _all_dead_mirror(ALL_DEAD * 10, True, True, 2, 2)


def test_all_dead_does_not_fire_under_twice_the_threshold():
    assert not _all_dead_mirror(ALL_DEAD - 1, True, True, 20, 20)
    assert not _all_dead_mirror(DEAD, True, True, 20, 20)


def test_all_dead_does_not_fire_with_price_disconnected():
    assert not _all_dead_mirror(ALL_DEAD * 10, True, False, 20, 20)
    assert not _all_dead_mirror(ALL_DEAD * 10, False, True, 20, 20)


def test_all_dead_needs_every_eligible_front_dead_and_consecutive_evals():
    assert not _all_dead_mirror(ALL_DEAD, True, True, 19, 20)
    assert not _all_dead_mirror(ALL_DEAD, True, True, 3, 3, evals=REQUIRED - 1)


def test_all_dead_measures_from_the_freshest_dead_front():
    # Sol r1: one long-dead front must not shorten the fleet-wide patience.
    assert not _all_dead_from_ages([3600, 601, 601])
    assert not _all_dead_from_ages([3600, ALL_DEAD - 1, ALL_DEAD])
    assert _all_dead_from_ages([3600, ALL_DEAD, ALL_DEAD + 5])


def test_all_dead_needs_session_coverage_across_the_whole_window():
    # A front whose session began inside the 20-minute window fails closed.
    assert not _all_dead_from_ages([ALL_DEAD] * 5, window_eligible=4)
    assert _all_dead_from_ages([ALL_DEAD] * 5, window_eligible=5)
