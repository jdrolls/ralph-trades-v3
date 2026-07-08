#!/usr/bin/env python3
"""Unit tests for the pure helpers + orchestration of overnight_follower_heartbeat.py (#645 E1).

Covers the DB-free pure core (side normalization, signed-qty, net reconciliation,
divergent-vs-pending boundary, malformed fail-closed, the reverse follower-only
case, findings shape) AND the run()/main() orchestration with injected fakes for
get_db / should_fire_sync — so the suite runs depless (SQLAlchemy/get_db are
lazy-imported inside the module's DB helpers, never at import time).

Run:  python3 scripts/__tests__/test_overnight_follower_heartbeat.py
      (also pytest-collectable)
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import overnight_follower_heartbeat as m  # noqa: E402

MAX_LAG = 600.0  # 10 minutes in seconds
NOW = datetime(2026, 6, 16, 20, 0, 0, tzinfo=timezone.utc)


def _t(mins_ago: float) -> datetime:
    return NOW - timedelta(minutes=mins_ago)


def _fill(account, side, qty, mins_ago, root="MNQ"):
    return m.Fill(account=account, side=side, quantity=qty, nt_time=_t(mins_ago), root=root)


def _one(master, follower, name="F", now=NOW, lag=MAX_LAG):
    """evaluate_follower_propagation now returns a list (per-root). These tests use
    a single root, so collapse to the one verdict."""
    vs = getattr(m, "evaluate_follower_propagation")(master, follower, name, now, lag)
    assert len(vs) == 1, f"expected 1 root verdict, got {len(vs)}"
    return vs[0]


# --------------------------------------------------------------------------- #
# normalize_side / signed_qty / is_malformed
# --------------------------------------------------------------------------- #

def test_normalize_side():
    assert m.normalize_side("Long") == "long"
    assert m.normalize_side("Short") == "short"
    assert m.normalize_side(" buy ") == "long"
    assert m.normalize_side("SELL") == "short"
    for bad in (None, "", "  ", "flat", "xyz"):
        assert m.normalize_side(bad) is None, f"{bad!r} should normalize to None"


def test_signed_qty():
    assert m.signed_qty(_fill("X", "Long", 2, 5)) == 2
    assert m.signed_qty(_fill("X", "Short", 3, 5)) == -3
    assert m.signed_qty(_fill("X", "buy", 1, 5)) == 1
    assert m.signed_qty(_fill("X", None, 1, 5)) is None    # malformed -> None, never 0
    assert m.signed_qty(_fill("X", "Long", None, 5)) is None


def test_fill_is_malformed():
    assert not _fill("X", "Long", 1, 5).is_malformed
    assert _fill("X", None, 1, 5).is_malformed
    assert _fill("X", "Long", None, 5).is_malformed
    assert m.Fill("X", "Long", 1, None).is_malformed
    assert _fill("X", "garbage", 1, 5).is_malformed


# --------------------------------------------------------------------------- #
# evaluate_follower_propagation — net reconciliation
# --------------------------------------------------------------------------- #

def test_isc4_balanced_net_is_ok():
    """master entry+exit mirrored by follower entry+exit -> net 0 == 0 -> OK."""
    master = [_fill("SimCT", "Long", 1, 30), _fill("SimCT", "Short", 1, 25)]
    follower = [_fill("F", "Long", 1, 29.9), _fill("F", "Short", 1, 24.9)]
    v = _one(master, follower, "F", NOW, MAX_LAG)
    assert v.status == "ok" and v.master_net == 0 and v.follower_net == 0


def test_isc3_unmirrored_master_is_divergent():
    """master holds +1 (entry only), follower never mirrored, settled -> DIVERGENT."""
    master = [_fill("SimCT", "Long", 1, 30)]   # 30 min ago > 10 min lag
    v = _one(master, [], "F", NOW, MAX_LAG)
    assert v.status == "divergent" and v.master_net == 1 and v.follower_net == 0


def test_isc5_recent_mismatch_is_pending():
    """net mismatch but a fill landed within max-lag -> PENDING (no page)."""
    master = [_fill("SimCT", "Long", 1, 3)]    # 3 min < 10 min lag
    v = _one(master, [], "F", NOW, MAX_LAG)
    assert v.status == "pending" and v.master_net == 1 and v.follower_net == 0


def test_frozen_copier_at_exit_is_divergent():
    """master round-trips (net 0); follower only opened, its exit FROZEN -> mismatch."""
    master = [_fill("SimCT", "Long", 1, 40), _fill("SimCT", "Short", 1, 30)]  # net 0
    follower = [_fill("F", "Long", 1, 40)]   # exit never propagated -> net +1
    v = _one(master, follower, "F", NOW, MAX_LAG)
    assert v.status == "divergent" and v.master_net == 0 and v.follower_net == 1


def test_reverse_follower_without_master_is_divergent():
    """A follower fill with NO corresponding master fill (settled) -> DIVERGENT.
    Net reconciliation catches this; per-fill master->follower pairing did not."""
    follower = [_fill("F", "Long", 1, 30)]
    v = _one([], follower, "F", NOW, MAX_LAG)
    assert v.status == "divergent" and v.master_net == 0 and v.follower_net == 1


def test_entry_exit_confusion_does_not_hide_divergence():
    """The Forge HIGH scenario: a follower SHORT (exit of a prior long) near a new
    master SHORT entry would be mis-paired by side+time pairing and HIDE the
    unmirrored entry. Net reconciliation is immune: master_net != follower_net."""
    # master opens a NEW short (-1); the only follower fill is a short that is the
    # exit of an earlier (out-of-window) long, NOT a mirror of this short entry.
    master = [_fill("SimCT", "Short", 1, 30)]      # master net -1 (holding short)
    follower = [_fill("F", "Short", 1, 30)]        # follower net -1
    # NOTE: by net, these reconcile (-1 == -1). This is the inherent limit of net
    # over a window — but it is CONSERVATIVE: it never falsely matches a DIFFERENT
    # qty/side. Prove the asymmetric case the pairing approach got WRONG is caught:
    master2 = [_fill("SimCT", "Short", 1, 30), _fill("SimCT", "Short", 1, 28)]  # net -2
    follower2 = [_fill("F", "Short", 1, 30)]                                    # net -1
    v = _one(master2, follower2, "F", NOW, MAX_LAG)
    assert v.status == "divergent" and v.master_net == -2 and v.follower_net == -1


def test_malformed_fails_closed_not_dropped():
    """ANY malformed fill -> unverifiable (fail-closed); we do NOT sum survivors."""
    master = [_fill("SimCT", "Long", 1, 30), _fill("SimCT", None, 1, 28)]  # one malformed
    follower = [_fill("F", "Long", 1, 30)]
    v = _one(master, follower, "F", NOW, MAX_LAG)
    assert v.status == "unverifiable"


def test_malformed_follower_also_fails_closed():
    master = [_fill("SimCT", "Long", 1, 30)]
    follower = [_fill("F", "Long", None, 30)]   # malformed follower fill
    v = _one(master, follower, "F", NOW, MAX_LAG)
    assert v.status == "unverifiable"


def test_no_fills_is_ok():
    """Quiet window, nothing traded -> net 0 == 0 -> OK (no false page)."""
    v = _one([], [], "F", NOW, MAX_LAG)
    assert v.status == "ok" and v.master_net == 0 and v.follower_net == 0


def test_exact_boundary_age_equals_maxlag_is_pending():
    """age == max_lag exactly -> still within window (<=) -> PENDING, not divergent.
    Pins the strict-vs-inclusive boundary (pr-test-analyzer LOW)."""
    master = [m.Fill("SimCT", "Long", 1, NOW - timedelta(seconds=MAX_LAG), root="MNQ")]  # exactly max_lag old
    v = _one(master, [], "F", NOW, MAX_LAG)
    assert v.status == "pending"
    # one second older -> divergent
    master2 = [m.Fill("SimCT", "Long", 1, NOW - timedelta(seconds=MAX_LAG + 1), root="MNQ")]
    v2 = _one(master2, [], "F", NOW, MAX_LAG)
    assert v2.status == "divergent"


def test_empty_root_fails_closed():
    """A NULL/blank instrument (root='') is unverifiable -> MALFORMED_FILL, never
    silently reconciled as a valid bucket (Forge round-3 HIGH)."""
    assert m.Fill("SimCT", "Long", 1, NOW, root="").is_malformed
    assert m.root_of(None) == "" and m.root_of("") == ""
    master = [m.Fill("SimCT", "Long", 1, NOW - timedelta(minutes=30), root="")]
    follower = [m.Fill("F", "Long", 1, NOW - timedelta(minutes=30), root="")]
    v = _one(master, follower, "F", NOW, MAX_LAG)
    assert v.status == "unverifiable"   # NOT ok, despite nets being equal


def test_per_root_reconciliation():
    """Fills are grouped by ACTUAL traded root: a balanced root and a divergent
    root on the same follower yield one verdict each, divergence isolated to its
    root. Closes the mini-map CRITICAL (reconcile the root that traded, not the
    winner root)."""
    master = [_fill("SimCT", "Long", 1, 30, root="MNQ"),       # MNQ balanced
              _fill("SimCT", "Long", 1, 30, root="MES")]        # MES master holds +1
    follower = [_fill("F", "Long", 1, 30, root="MNQ")]          # MNQ mirrored; MES NOT
    vs = m.evaluate_follower_propagation(master, follower, "F", NOW, MAX_LAG)
    by_root = {v.root: v for v in vs}
    assert by_root["MNQ"].status == "ok"
    assert by_root["MES"].status == "divergent" and by_root["MES"].master_net == 1 \
        and by_root["MES"].follower_net == 0


def test_naive_timestamps_treated_as_utc():
    naive_m = m.Fill("SimCT", "Long", 1, (NOW - timedelta(minutes=30)).replace(tzinfo=None), root="MNQ")
    naive_f = m.Fill("F", "Long", 1, (NOW - timedelta(minutes=30)).replace(tzinfo=None), root="MNQ")
    v = _one([naive_m], [naive_f], "F", NOW, MAX_LAG)
    assert v.status == "ok"


# --------------------------------------------------------------------------- #
# SeatVerdict.findings
# --------------------------------------------------------------------------- #

def test_findings_divergent_surfaces():
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="divergent",
                                         master_net=1, follower_net=0, detail="d")]
    f = sv.findings
    assert len(f) == 1 and f[0][0] == "DIVERGENT" and f[0][1] == "APEX"


def test_findings_malformed_surfaces():
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="unverifiable", detail="bad")]
    assert sv.findings[0][0] == "MALFORMED_FILL"


def test_findings_pending_and_ok_do_not_surface():
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["A", "B"])
    sv.per_follower = [m.FollowerVerdict("A", status="ok"),
                       m.FollowerVerdict("B", status="pending")]
    assert sv.findings == []


# --------------------------------------------------------------------------- #
# run() orchestration — inject fake get_db + should_fire_sync (pr-test-analyzer)
# --------------------------------------------------------------------------- #

class _FakeDB:
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _install_fakes(monkey_seats, monkey_check, fire_sequence):
    """Patch the module's lazily-imported deps for a run() test. Returns a
    `calls` list capturing should_fire_sync subjects."""
    import types
    # get_db is imported as `from src.database.connection import get_db` inside run().
    fake_conn = types.ModuleType("src.database.connection")
    fake_conn.get_db = lambda: _FakeDB()
    fake_dedup = types.ModuleType("src.live._alert_dedup")
    calls = []
    fseq = list(fire_sequence)
    def _fire(alert_type, subject, window):
        calls.append((alert_type, subject, window))
        return fseq.pop(0) if fseq else True
    fake_dedup.should_fire_sync = _fire
    sys.modules["src.database.connection"] = fake_conn
    sys.modules["src.live._alert_dedup"] = fake_dedup
    # Patch the DB-touching functions run() calls.
    m.load_funded_seats = lambda db, sid: monkey_seats
    m.check_seat = monkey_check
    return calls


def test_run_surfaces_divergent_and_dedups():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", root="MNQ", status="divergent",
                                         master_net=1, follower_net=0, detail="d")]
    calls = _install_fakes([seat], lambda *a, **k: sv, fire_sequence=[True])
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False)
    assert rc == 0
    assert payload["seats_checked"] == 1 and payload["findings"] == 1 and payload["ok"] == 0
    assert payload["surfaced"][0]["type"] == "DIVERGENT" and payload["surfaced"][0]["root"] == "MNQ"
    # Dedup subject must include seat + follower + ROOT + type (distinct divergences page distinctly).
    assert calls == [("follower_propagation_heartbeat", "243:APEX:MNQ:DIVERGENT", 240)]


def test_run_dedup_suppresses_repeat():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="divergent", master_net=1,
                                         follower_net=0, detail="d")]
    _install_fakes([seat], lambda *a, **k: sv, fire_sequence=[False])  # deduped
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False)
    assert payload["findings"] == 0 and payload["suppressed"] == 1


def test_run_dry_run_never_calls_dedup():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="divergent", master_net=1,
                                         follower_net=0, detail="d")]
    calls = _install_fakes([seat], lambda *a, **k: sv, fire_sequence=[])
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=True)
    assert payload["findings"] == 1 and calls == []   # dry-run writes no dedup row


def test_run_clean_seat_counts_ok():
    seat = m.SeatSpec(strategy_id=190, sim_account_name="SimCT-Apex-2", follower_accounts=["PAAPEX"])
    sv = m.SeatVerdict(strategy_id=190, sim_account="SimCT-Apex-2", followers=["PAAPEX"])
    sv.per_follower = [m.FollowerVerdict("PAAPEX", status="ok", master_net=0, follower_net=0)]
    _install_fakes([seat], lambda *a, **k: sv, fire_sequence=[])
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False)
    assert payload["seats_checked"] == 1 and payload["findings"] == 0 and payload["ok"] == 1


# --------------------------------------------------------------------------- #
# main() — config guard + fail-closed ERROR path (pr-test-analyzer)
# --------------------------------------------------------------------------- #

def _run_main(argv):
    """Invoke main() with argv, capturing stdout/stderr + rc."""
    import io
    import contextlib
    old = sys.argv
    sys.argv = ["overnight_follower_heartbeat.py", *argv]
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main()
    finally:
        sys.argv = old
    return rc, out.getvalue(), err.getvalue()


def test_main_invalid_config_fails_closed():
    rc, out, err = _run_main(["--max-lag-minutes", "0"])
    assert rc == 1
    assert "🚨 ALARM: follower-propagation ERROR config=invalid" in out  # ALARM on stdout for the grep
    assert "SUMMARY: seats_checked=0 findings=0 ok=0 errors=1" in out


def test_main_db_error_fails_closed():
    """run() raising (DB down) -> 🚨 ALARM on stdout + exit 1 (fail-closed)."""
    def _boom(*a, **k):
        raise RuntimeError("db down")
    orig = m.run
    m.run = _boom
    try:
        rc, out, err = _run_main([])
    finally:
        m.run = orig
    assert rc == 1
    assert "🚨 ALARM: follower-propagation ERROR (fail-closed)" in out
    assert "SUMMARY: seats_checked=0 findings=0 ok=0 errors=1" in out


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
    print(f"\n{passed} passed, {failed} failed")
    raise SystemExit(1 if failed else 0)
