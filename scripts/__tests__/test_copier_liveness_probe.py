#!/usr/bin/env python3
"""Unit tests for the E3 (#652) DIRECT CrossTrade current-position + Copier-liveness
probe added to overnight_follower_heartbeat.py.

Covers the DB-free pure core (CtPos malformed/root, evaluate_direct_positions:
boundary-1 follower-only stale, boundary-2 symmetric, AC#3 frozen-Copier-with-no-
trades, pending-vs-divergent, empty-root fail-closed, per-root isolation), the
source-aware findings typing, and the run()/check_seat orchestration with injected
fakes for get_db / should_fire_sync / fetch_current_ct_positions — so the suite
runs depless (SQLAlchemy + CrossTrade are lazy-imported inside the DB helpers).

Run:  python3 scripts/__tests__/test_copier_liveness_probe.py
      (also pytest-collectable)
"""
import ast
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import overnight_follower_heartbeat as m  # noqa: E402

# Capture the REAL DB-touching functions at import time (before any test — or any
# sibling test file — monkeypatches the shared module). Tests that exercise the
# real check_seat use these so a prior test's lambda can't leak in (collection-
# order pollution, the graduated sibling-pollution gotcha).
_PATCHABLE = ("load_funded_seats", "check_seat", "fetch_seat_fills",
              "fetch_current_ct_positions", "_master_has_open_position")
_REAL_FNS = {n: getattr(m, n) for n in _PATCHABLE}
_REAL_CHECK_SEAT = _REAL_FNS["check_seat"]


def _restore_module_globals():
    """Restore every monkeypatched DB-touching global to its real function. Without
    this, a test that installs a fake check_seat / fetch_seat_fills leaks it into
    the NEXT test (no teardown) — green only by collection-order luck (pr-test
    HIGH). Applied via an autouse pytest fixture AND the standalone runner."""
    for n, fn in _REAL_FNS.items():
        setattr(m, n, fn)


_FAKE_MODULES = ("src.database.connection", "src.live._alert_dedup", "src.live.session")

try:
    import pytest  # noqa: E402

    @pytest.fixture(autouse=True)
    def _auto_restore_globals():
        saved = {k: sys.modules.get(k) for k in _FAKE_MODULES}
        yield
        _restore_module_globals()
        for k, orig in saved.items():
            if orig is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = orig
except ImportError:  # depless standalone run — the __main__ loop restores instead
    pass

MAX_LAG = 600.0  # 10 minutes in seconds
NOW = datetime(2026, 6, 17, 20, 0, 0, tzinfo=timezone.utc)

# Pinned instants for the CME Globex market gate in run()/_emit(). Mirrors
# test_overnight_follower_heartbeat.py so both suites for this module agree.
WEEKDAY_OPEN = datetime(2026, 6, 16, 20, 0, 0, tzinfo=timezone.utc)    # Tue 16:00 ET
WEEKEND_CLOSED = datetime(2026, 6, 13, 20, 0, 0, tzinfo=timezone.utc)  # Sat 16:00 ET


def _t(mins_ago: float) -> datetime:
    return NOW - timedelta(minutes=mins_ago)


def _pos(account, net, instrument="MNQ 09-26"):
    return m.CtPos(account=account, instrument=instrument, net_pos=net)


def _fill(account, side, qty, mins_ago, root="MNQ"):
    return m.Fill(account=account, side=side, quantity=qty, nt_time=_t(mins_ago), root=root)


def _dir(master_pos, follower_pos, latest=None, name="F", now=NOW, lag=MAX_LAG):
    return m.evaluate_direct_positions(master_pos, follower_pos, name, latest or {}, now, lag)


def _one(master_pos, follower_pos, **kw):
    vs = _dir(master_pos, follower_pos, **kw)
    assert len(vs) == 1, f"expected 1 root verdict, got {len(vs)}: {vs}"
    return vs[0]


# --------------------------------------------------------------------------- #
# CtPos pure properties
# --------------------------------------------------------------------------- #

def test_ctpos_root_and_malformed():
    assert _pos("A", 1, "MNQ 09-26").root == "MNQ"
    assert _pos("A", -2, "MGC.v.0").root == "MGC"
    assert not _pos("A", 1, "MNQ 09-26").is_malformed
    assert m.CtPos("A", "MNQ 09-26", None).is_malformed       # NULL qty
    assert m.CtPos("A", "", 1).is_malformed                    # blank instrument -> empty root
    assert m.CtPos("A", None, 1).is_malformed                  # None instrument -> empty root


# --------------------------------------------------------------------------- #
# evaluate_direct_positions — the E3 core
# --------------------------------------------------------------------------- #

def test_isc3_boundary1_follower_only_stale_is_divergent():
    """Follower holds +1, master FLAT, no recent fill -> POSITION_DIVERGENT.
    This is the boundary the bounded-fill model cannot see (follower opening fill
    predates the window). Current-state read catches it."""
    v = _one([], [_pos("F", 1)])
    assert v.status == "divergent" and v.source == "position"
    assert v.master_net == 0 and v.follower_net == 1


def test_isc5_ac3_master_holds_follower_flat_is_divergent():
    """AC#3 via positions: master holds +1, follower flat (frozen Copier), no
    recent fill -> POSITION_DIVERGENT even with NO trades in the window."""
    v = _one([_pos("M", 1)], [])
    assert v.status == "divergent" and v.source == "position"
    assert v.master_net == 1 and v.follower_net == 0


def test_isc4_boundary2_symmetric_caught_by_current_state():
    """Boundary-2: a follower whose opening leg predates the window would net-match
    by bounded fills, but its TRUE current position differs. Current-state read:
    master -2 vs follower -1 -> DIVERGENT."""
    v = _one([_pos("M", -2)], [_pos("F", -1)])
    assert v.status == "divergent" and v.master_net == -2 and v.follower_net == -1


def test_matched_current_nets_is_ok():
    v = _one([_pos("M", 1)], [_pos("F", 1)])
    assert v.status == "ok" and v.master_net == 1 and v.follower_net == 1


def test_isc7_recent_fill_makes_mismatch_pending():
    """A current mismatch WITH a fill inside max-lag is still propagating -> PENDING
    (no false page during active copy)."""
    latest = {"MNQ": _t(3)}   # 3 min ago < 10 min lag
    v = _one([_pos("M", 1)], [], latest=latest)
    assert v.status == "pending"


def test_isc7_old_fill_does_not_suppress_divergence():
    latest = {"MNQ": _t(30)}  # 30 min ago > lag -> settled
    v = _one([_pos("M", 1)], [], latest=latest)
    assert v.status == "divergent"


def test_exact_boundary_age_equals_maxlag_is_pending():
    latest = {"MNQ": NOW - timedelta(seconds=MAX_LAG)}        # exactly == lag -> inclusive
    assert _one([_pos("M", 1)], [], latest=latest).status == "pending"
    latest2 = {"MNQ": NOW - timedelta(seconds=MAX_LAG + 1)}   # one second older -> divergent
    assert _one([_pos("M", 1)], [], latest=latest2).status == "divergent"


def test_isc8_empty_root_position_fails_closed():
    """A current position with blank instrument (root='') -> POSITION_MALFORMED,
    never silently reconciled even if nets would match."""
    v = _one([m.CtPos("M", "", 1)], [m.CtPos("F", "", 1)])
    assert v.status == "unverifiable" and v.source == "position"


def test_per_root_isolation():
    master = [_pos("M", 1, "MNQ 09-26"), _pos("M", 1, "MES 09-26")]
    follower = [_pos("F", 1, "MNQ 09-26")]   # MNQ mirrored; MES not
    vs = _dir(master, follower)
    by_root = {v.root: v for v in vs}
    assert by_root["MNQ"].status == "ok"
    assert by_root["MES"].status == "divergent" and by_root["MES"].follower_net == 0


def test_both_flat_yields_no_verdict():
    """No positions either side -> no roots -> no verdict -> no finding (correctly
    flat, never a false page)."""
    assert _dir([], []) == []


# --------------------------------------------------------------------------- #
# SeatVerdict.findings — source-aware typing (E1 unchanged, E3 distinct)
# --------------------------------------------------------------------------- #

def test_findings_position_divergent_distinct_type():
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", root="MNQ", status="divergent",
                                         source="position", master_net=1, follower_net=0)]
    f = sv.findings
    assert f and f[0][0] == "POSITION_DIVERGENT" and f[0][2] == "MNQ"


def test_findings_position_malformed_distinct_type():
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="unverifiable", source="position")]
    assert sv.findings[0][0] == "POSITION_MALFORMED"


def test_findings_fill_source_unchanged_regression():
    """E1 fill-source verdicts keep their original type strings."""
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["A", "B"])
    sv.per_follower = [m.FollowerVerdict("A", status="divergent", source="fill"),
                       m.FollowerVerdict("B", status="unverifiable", source="fill")]
    types = {f[0] for f in sv.findings}
    assert types == {"DIVERGENT", "MALFORMED_FILL"}


# --------------------------------------------------------------------------- #
# run() / check_seat orchestration with injected fakes
# --------------------------------------------------------------------------- #

class _FakeDB:
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _install_fakes(seats, check_fn, fire_sequence, ct_fetch=None, open_subjects=(),
                   market_open: bool = True):
    import types
    fake_conn = types.ModuleType("src.database.connection")
    fake_conn.get_db = lambda: _FakeDB()
    fake_dedup = types.ModuleType("src.live._alert_dedup")
    calls = []
    acknowledge_calls = []
    fseq = list(fire_sequence)
    def _classify(alert_type, subject, window):
        calls.append((alert_type, subject, window))
        raw = fseq.pop(0) if fseq else True
        # Backward-compat: True → "new", False → "suppressed"
        if raw is True:
            return "new"
        if raw is False:
            return "suppressed"
        return raw
    fake_dedup.classify_fire_sync = _classify
    fake_dedup.record_fire_sync = lambda *a, **kw: None
    fake_dedup.list_open_subjects_sync = lambda *a, **kw: list(open_subjects)
    fake_dedup.acknowledge_sync = lambda *a, **kw: acknowledge_calls.append(a)
    # Preserve the established (calls, fetch_calls) return contract while exposing
    # clear-sweep writes for the market-closed liveness assertion below.
    _install_fakes.acknowledge_calls = acknowledge_calls
    fake_session = types.ModuleType("src.live.session")
    fake_session.cme_globex_open = lambda et: market_open
    sys.modules["src.database.connection"] = fake_conn
    sys.modules["src.live._alert_dedup"] = fake_dedup
    sys.modules["src.live.session"] = fake_session
    m.load_funded_seats = lambda db, sid: seats
    m.check_seat = check_fn
    m._master_has_open_position = lambda db, sid: False   # default: master flat (no DB hit)
    fetch_calls = []
    def _fetch(accounts):
        fetch_calls.append(list(accounts))
        if ct_fetch is None:
            raise AssertionError("fetch_current_ct_positions should not be called")
        if isinstance(ct_fetch, Exception):
            raise ct_fetch
        return ct_fetch
    m.fetch_current_ct_positions = _fetch
    return calls, fetch_calls


def _seat(sid=243, sim="SimCT-Apex3", followers=("APEX",)):
    return m.SeatSpec(strategy_id=sid, sim_account_name=sim, follower_accounts=list(followers))


def test_isc13_ct_probe_off_never_fetches_and_e1_only():
    """ct_probe=False (the run() default) -> no CT read, no position verdicts:
    E1 behavior byte-for-byte unchanged."""
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="ok", master_net=0, follower_net=0)]
    calls, fetch_calls = _install_fakes([_seat()], lambda *a, **k: sv, [], ct_fetch=None)
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                        now_utc=WEEKDAY_OPEN)  # ct_probe defaults False
    assert rc == 0 and payload["ok"] == 1 and payload["ct_probe"] is False
    assert fetch_calls == []   # never called


def test_isc10_one_fetch_for_all_accounts():
    """A single CT fetch covers EVERY account across all seats (one REST call)."""
    seats = [_seat(243, "SimCT-Apex3", ["APEX"]), _seat(190, "SimCT-Apex-2", ["PAAPEX"])]
    sv_ok = m.SeatVerdict(strategy_id=0, sim_account="x", followers=[])
    sv_ok.per_follower = [m.FollowerVerdict("x", status="ok")]
    _, fetch_calls = _install_fakes(seats, lambda *a, **k: sv_ok, [], ct_fetch={})
    m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False, ct_probe=True,
          now_utc=WEEKDAY_OPEN)
    assert len(fetch_calls) == 1
    assert fetch_calls[0] == sorted(["SimCT-Apex3", "APEX", "SimCT-Apex-2", "PAAPEX"])


def test_isc3_run_surfaces_position_divergent():
    """End-to-end: a real check_seat produces a POSITION_DIVERGENT from injected CT
    positions; run() surfaces it with a root+type dedup subject."""
    ct = {"SimCT-Apex3": [_pos("SimCT-Apex3", 1)], "APEX": []}   # master +1, follower flat
    calls, fetch_calls = _install_fakes([_seat()], _REAL_CHECK_SEAT, [True], ct_fetch=ct)
    # Patch only the FILLS fetch so check_seat runs for real with no in-window fills.
    m.fetch_seat_fills = lambda db, seat, now, lb: ([], {"APEX": []})
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False, ct_probe=True,
                        now_utc=WEEKDAY_OPEN)
    assert rc == 0 and payload["findings"] == 1
    surf = payload["surfaced"][0]
    assert surf["type"] == "POSITION_DIVERGENT" and surf["root"] == "MNQ"
    assert calls == [("follower_propagation_heartbeat", "243:APEX:MNQ:POSITION_DIVERGENT", 240)]


def test_isc6_ac3_copier_unreachable_pages_and_e1_still_runs():
    """CT read failure -> deduped COPIER_UNREACHABLE finding + exit 0, and the
    bounded-fill (E1) check STILL runs (a CT outage does not crash the heartbeat)."""
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    e1_ran = {"n": 0}
    def _check(db, seat, now, lb, lag, ct_positions=None):
        e1_ran["n"] += 1
        assert ct_positions is None   # CT failed -> per-seat position check skipped
        return sv
    calls, fetch_calls = _install_fakes([_seat()], _check, [True],
                                        ct_fetch=RuntimeError("CT 503"))
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False, ct_probe=True,
                        now_utc=WEEKDAY_OPEN)
    assert rc == 0                                  # fail-closed page, NOT crash
    assert payload["findings"] == 1
    assert payload["surfaced"][0]["type"] == "COPIER_UNREACHABLE"
    assert e1_ran["n"] == 1                         # E1 check still ran
    assert calls and calls[0][1] == "0:all:-:COPIER_UNREACHABLE"


def test_isc6_copier_unreachable_is_log_only_when_market_closed():
    """ISC#6/AC#3: a closed-market Copier outage remains open but does not page.
    The observed subject must survive the clear sweep, while E1 still runs."""
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    e1_ran = {"n": 0}
    subject = "0:all:-:COPIER_UNREACHABLE"

    def _check(db, seat, now, lb, lag, ct_positions=None):
        e1_ran["n"] += 1
        assert ct_positions is None
        return sv

    calls, _ = _install_fakes([_seat()], _check, [True],
                              ct_fetch=RuntimeError("CT 503"), open_subjects=[subject],
                              market_open=False)
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                        ct_probe=True, now_utc=WEEKEND_CLOSED)
    assert rc == 0 and payload["findings"] == 0
    assert payload["cleared"] == [] and _install_fakes.acknowledge_calls == []
    assert e1_ran["n"] == 1
    assert calls == []  # market-closed liveness branch returns before classification


def test_isc12_dry_run_reads_ct_but_no_dedup_write():
    """--dry-run still queries CT (read-only) but writes no dedup row."""
    ct = {"SimCT-Apex3": [_pos("SimCT-Apex3", 1)], "APEX": []}
    calls, fetch_calls = _install_fakes([_seat()], _REAL_CHECK_SEAT, [], ct_fetch=ct)
    m.fetch_seat_fills = lambda db, seat, now, lb: ([], {"APEX": []})
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=True, ct_probe=True,
                        now_utc=WEEKDAY_OPEN)
    assert payload["findings"] == 1 and fetch_calls == [["APEX", "SimCT-Apex3"]]
    assert calls == []   # dry-run wrote no dedup row


def test_check_seat_integration_adds_position_verdict():
    """check_seat with ct_positions appends BOTH a fill verdict and a position
    verdict per follower; the recent-fill pending suppression uses the same run's
    fills."""
    seat = _seat()
    m.fetch_seat_fills = lambda db, seat, now, lb: ([], {"APEX": []})   # no fills
    ct = {"SimCT-Apex3": [_pos("SimCT-Apex3", 1)], "APEX": []}          # master +1 follower flat
    sv = _REAL_CHECK_SEAT(None, seat, NOW, 60, MAX_LAG, ct_positions=ct)  # real, not the global
    srcs = {v.source for v in sv.per_follower}
    assert "fill" in srcs and "position" in srcs
    pos_v = [v for v in sv.per_follower if v.source == "position"]
    assert pos_v and pos_v[0].status == "divergent"


def test_valid_root_null_qty_position_fails_closed_end_to_end():
    """A position with a VALID root but NULL qty -> POSITION_MALFORMED through the
    full evaluate path (not just the CtPos property)."""
    v = _one([m.CtPos("M", "MNQ 09-26", None)], [_pos("F", 1)])
    assert v.status == "unverifiable" and v.source == "position"


def test_multiple_positions_same_root_net_summed():
    """sum() over >1 position per account+root: master holds two MNQ legs (+1, +1
    = +2) vs follower +1 -> divergent at the SUMMED net (guards the single-element
    coincidence)."""
    v = _one([_pos("M", 1), _pos("M", 1)], [_pos("F", 1)])
    assert v.status == "divergent" and v.master_net == 2 and v.follower_net == 1


def test_dry_run_with_ct_failure_pages_but_no_dedup():
    """--dry-run + a CT read failure -> COPIER_UNREACHABLE surfaced (read-only page)
    but NO dedup row written (dry-run suppresses the dedup call)."""
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    calls, fetch_calls = _install_fakes([_seat()], lambda *a, **k: sv, [],
                                        ct_fetch=RuntimeError("CT down"))
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=True, ct_probe=True,
                        now_utc=WEEKDAY_OPEN)
    assert rc == 0 and payload["findings"] == 1
    assert payload["surfaced"][0]["type"] == "COPIER_UNREACHABLE"
    assert calls == []   # dry-run wrote no dedup row even for the liveness alarm


def test_isc7_multifollower_master_fill_does_not_mask_second_follower():
    """Forge HIGH #677: a recent MASTER fill (shared across a seat's followers,
    mirrored to A but NOT B) must NOT downgrade follower B's settled, fill-
    independent POSITION_DIVERGENT to PENDING. The PENDING grace is per-follower
    (B's OWN fills), so a master-only fill cannot mask B. Uses the REAL check_seat
    (captured at import) so a prior test's lambda can't leak in."""
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3",
                      follower_accounts=["A", "B"])
    master_fills = [_fill("SimCT-Apex3", "Long", 1, 3, root="MNQ")]   # 3 min ago < lag
    a_fills = [_fill("A", "Long", 1, 3, root="MNQ")]                  # A mirrored
    b_fills = []                                                       # B never mirrored
    m.fetch_seat_fills = lambda db, s, now, lb: (master_fills, {"A": a_fills, "B": b_fills})
    ct = {"SimCT-Apex3": [_pos("SimCT-Apex3", 1)], "A": [_pos("A", 1)], "B": []}
    sv = _REAL_CHECK_SEAT(None, seat, NOW, 60, MAX_LAG, ct_positions=ct)
    pos = {v.follower: v for v in sv.per_follower if v.source == "position"}
    assert pos["A"].status == "ok"
    assert pos["B"].status == "divergent", \
        f"follower B masked to {pos['B'].status} by the master's fill (Forge HIGH #677)"


def test_master_open_but_ct_empty_fails_closed():
    """silent-failure-hunter HIGH/MEDIUM #677: Ralph holds an OPEN master position
    but the CT read attributed ZERO positions to the master (degraded /positions
    read that returns [] without raising, OR a master account-name mismatch) ->
    fail-CLOSED (master) POSITION_DIVERGENT, not silently CLEAN."""
    seat = _seat()
    m.fetch_seat_fills = lambda db, s, now, lb: ([], {"APEX": []})
    m._master_has_open_position = lambda db, sid: True       # Ralph thinks master holds
    ct = {"SimCT-Apex3": [], "APEX": []}                     # CT attributed nothing
    sv = _REAL_CHECK_SEAT(None, seat, NOW, 60, MAX_LAG, ct_positions=ct)
    masterf = [v for v in sv.per_follower if v.follower == "(master)"]
    assert masterf and masterf[0].status == "divergent" and masterf[0].source == "position"
    # And it surfaces as a POSITION_DIVERGENT finding (pages).
    assert any(t == "POSITION_DIVERGENT" and who == "(master)"
               for (t, who, _r, _d) in sv.findings)


def test_master_flat_and_ct_empty_is_clean():
    """A genuinely-flat master (no open live_positions) with an empty CT read is
    legitimately CLEAN — no (master) finding, no false page on a normally-flat
    fleet (the common overnight/RTH case)."""
    seat = _seat()
    m.fetch_seat_fills = lambda db, s, now, lb: ([], {"APEX": []})
    m._master_has_open_position = lambda db, sid: False
    ct = {"SimCT-Apex3": [], "APEX": []}
    sv = _REAL_CHECK_SEAT(None, seat, NOW, 60, MAX_LAG, ct_positions=ct)
    assert not [v for v in sv.per_follower if v.follower == "(master)"]


def test_cme_globex_open_real_calendar_at_pinned_instants():
    """The market gate is FAKED in the run() tests above; assert the REAL calendar
    function still agrees with the two pinned instants, so the fake can't drift."""
    from zoneinfo import ZoneInfo
    sys.modules.pop("src.live.session", None)
    from src.live.session import cme_globex_open
    assert cme_globex_open(WEEKDAY_OPEN.astimezone(ZoneInfo("America/New_York")))
    assert not cme_globex_open(WEEKEND_CLOSED.astimezone(ZoneInfo("America/New_York")))


def test_every_run_call_in_this_suite_pins_the_clock():
    """Regression guard for #1480: an `m.run(...)` call without an explicit
    `now_utc=` reads the real wall clock, so the CME-Globex market gate in `_emit()`
    makes the test pass on weekdays and fail on weekends. Parse this file's own AST
    and require every `m.run(...)` call to pass `now_utc`."""
    with open(__file__, encoding="utf-8") as source:
        tree = ast.parse(source.read(), filename=__file__)
    missing = [node.lineno for node in ast.walk(tree)
               if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Attribute)
               and node.func.attr == "run"
               and isinstance(node.func.value, ast.Name)
               and node.func.value.id == "m"
               and not any(keyword.arg == "now_utc" for keyword in node.keywords)]
    assert not missing, f"m.run() calls without now_utc= at lines: {missing}"


# --------------------------------------------------------------------------- #
# Standalone runner (mirrors sibling tests; also pytest-collectable).
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = failed = 0
    for fn in fns:
        try:
            fn()
            passed += 1
            print(f"PASS {fn.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {fn.__name__}: {e!r}")
            traceback.print_exc()
        finally:
            _restore_module_globals()   # no monkeypatch leaks between tests
    print(f"\n{passed} passed, {failed} failed")
    raise SystemExit(1 if failed else 0)
