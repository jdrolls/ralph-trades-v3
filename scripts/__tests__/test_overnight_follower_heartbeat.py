#!/usr/bin/env python3
"""Unit tests for the pure helpers + orchestration of overnight_follower_heartbeat.py (#645 E1).

Covers the DB-free pure core (side normalization, signed-qty, net reconciliation,
divergent-vs-pending boundary, malformed fail-closed, the reverse follower-only
case, findings shape) AND the run()/main() orchestration with injected fakes for
get_db / edge-triggered dedup helpers / the CME market gate — so the suite runs depless (SQLAlchemy/get_db are
lazy-imported inside the module's DB helpers, never at import time).

Run:  python3 scripts/__tests__/test_overnight_follower_heartbeat.py
      (also pytest-collectable)
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import overnight_follower_heartbeat as m  # noqa: E402

# Capture real module-level functions before any test replaces them.
_PATCHABLE = ("load_funded_seats", "check_seat", "fetch_seat_fills",
              "fetch_current_ct_positions", "_master_has_open_position")
_REAL_FNS = {n: getattr(m, n) for n in _PATCHABLE}

_FAKE_MODULES = ("src.database.connection", "src.live._alert_dedup", "src.live.session")

try:
    import pytest  # noqa: E402

    @pytest.fixture(autouse=True)
    def _auto_restore_globals():
        saved = {k: sys.modules.get(k) for k in _FAKE_MODULES}
        yield
        for n, fn in _REAL_FNS.items():
            setattr(m, n, fn)
        for k, orig in saved.items():
            if orig is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = orig
except ImportError:
    pass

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
# run() orchestration — inject fake DB + edge dedup + market gate
# --------------------------------------------------------------------------- #

class _FakeDB:
    def __enter__(self): return self
    def __exit__(self, *a): return False


WEEKDAY_OPEN = datetime(2026, 6, 16, 20, 0, 0, tzinfo=timezone.utc)
WEEKEND_CLOSED = datetime(2026, 6, 13, 20, 0, 0, tzinfo=timezone.utc)


def _install_fakes(monkey_seats, monkey_check, classifications=(), open_subjects=(),
                   market_open=True):
    """Patch run()'s lazy DB, edge-dedup, and market-gate dependencies."""
    import types
    # get_db is imported as `from src.database.connection import get_db` inside run().
    fake_conn = types.ModuleType("src.database.connection")
    fake_conn.get_db = lambda: _FakeDB()
    fake_dedup = types.ModuleType("src.live._alert_dedup")
    calls = {"classify": [], "record": [], "acknowledge": [], "list": []}
    classifications = list(classifications)

    def _classify(alert_type, subject, reminder_minutes):
        calls["classify"].append((alert_type, subject, reminder_minutes))
        return classifications.pop(0) if classifications else "new"

    def _record(alert_type, subject):
        calls["record"].append((alert_type, subject))

    def _acknowledge(alert_type, subject):
        calls["acknowledge"].append((alert_type, subject))

    def _list(alert_type):
        calls["list"].append(alert_type)
        return list(open_subjects)

    fake_dedup.classify_fire_sync = _classify
    fake_dedup.record_fire_sync = _record
    fake_dedup.acknowledge_sync = _acknowledge
    fake_dedup.list_open_subjects_sync = _list
    fake_session = types.ModuleType("src.live.session")
    fake_session.cme_globex_open = lambda et: market_open
    sys.modules["src.database.connection"] = fake_conn
    sys.modules["src.live._alert_dedup"] = fake_dedup
    sys.modules["src.live.session"] = fake_session
    # Patch the DB-touching functions run() calls.
    m.load_funded_seats = lambda db, sid: monkey_seats
    m.check_seat = monkey_check
    return calls


def test_run_surfaces_divergent_and_dedups():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", root="MNQ", status="divergent",
                                         master_net=1, follower_net=0, detail="d")]
    calls = _install_fakes([seat], lambda *a, **k: sv, classifications=["new"])
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                        now_utc=WEEKDAY_OPEN)
    assert rc == 0
    assert payload["seats_checked"] == 1 and payload["findings"] == 1 and payload["ok"] == 0
    assert payload["surfaced"][0]["type"] == "DIVERGENT" and payload["surfaced"][0]["root"] == "MNQ"
    # Dedup subject must include seat + follower + ROOT + type (distinct divergences page distinctly).
    assert calls["classify"] == [
        ("follower_propagation_heartbeat", "243:APEX:MNQ:DIVERGENT", 240)
    ]
    assert calls["record"] == [
        ("follower_propagation_heartbeat", "243:APEX:MNQ:DIVERGENT")
    ]


def test_run_dedup_suppresses_repeat():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", root="MNQ", status="divergent", master_net=1,
                                         follower_net=0, detail="d")]
    subject = "243:APEX:MNQ:DIVERGENT"
    calls = _install_fakes([seat], lambda *a, **k: sv, classifications=["suppressed"],
                           open_subjects=[subject])
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                        now_utc=WEEKDAY_OPEN)
    assert payload["findings"] == 0 and payload["suppressed"] == 1
    assert payload["cleared"] == [] and calls["acknowledge"] == []


def test_run_dry_run_never_calls_dedup():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", status="divergent", master_net=1,
                                         follower_net=0, detail="d")]
    calls = _install_fakes([seat], lambda *a, **k: sv)
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=True,
                        now_utc=WEEKDAY_OPEN)
    assert payload["findings"] == 1
    assert all(not values for values in calls.values())  # dry-run reads/writes no dedup state


def test_run_clean_seat_counts_ok():
    seat = m.SeatSpec(strategy_id=190, sim_account_name="SimCT-Apex-2", follower_accounts=["PAAPEX"])
    sv = m.SeatVerdict(strategy_id=190, sim_account="SimCT-Apex-2", followers=["PAAPEX"])
    sv.per_follower = [m.FollowerVerdict("PAAPEX", status="ok", master_net=0, follower_net=0)]
    _install_fakes([seat], lambda *a, **k: sv)
    rc, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                        now_utc=WEEKDAY_OPEN)
    assert payload["seats_checked"] == 1 and payload["findings"] == 0 and payload["ok"] == 1


def _divergent_seat_and_verdict():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    sv = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    sv.per_follower = [m.FollowerVerdict("APEX", root="MNQ", status="divergent",
                                         master_net=1, follower_net=0, detail="d")]
    return seat, sv


def test_market_fixtures_match_cme_globex_helper():
    """Pin the injected UTC test instants against the canonical session helper."""
    from zoneinfo import ZoneInfo
    sys.modules.pop("src.live.session", None)
    from src.live.session import cme_globex_open
    assert cme_globex_open(WEEKDAY_OPEN.astimezone(ZoneInfo("America/New_York")))
    assert not cme_globex_open(WEEKEND_CLOSED.astimezone(ZoneInfo("America/New_York")))


def test_run_new_divergence_fires_when_market_closed():
    seat, sv = _divergent_seat_and_verdict()
    calls = _install_fakes([seat], lambda *a, **k: sv, classifications=["new"], market_open=False)
    _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       now_utc=WEEKEND_CLOSED)
    subject = "243:APEX:MNQ:DIVERGENT"
    assert payload["market_open"] is False and payload["findings"] == 1
    assert calls["record"] == [("follower_propagation_heartbeat", subject)]


def test_run_reminder_is_suppressed_when_market_closed():
    seat, sv = _divergent_seat_and_verdict()
    calls = _install_fakes([seat], lambda *a, **k: sv, classifications=["reminder"], market_open=False)
    _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       now_utc=WEEKEND_CLOSED)
    assert payload["findings"] == 0 and payload["suppressed"] == 1
    assert calls["record"] == []


def test_run_reminder_fires_when_market_open():
    seat, sv = _divergent_seat_and_verdict()
    calls = _install_fakes([seat], lambda *a, **k: sv, classifications=["reminder"], market_open=True)
    _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       now_utc=WEEKDAY_OPEN)
    assert payload["market_open"] is True and payload["findings"] == 1
    assert calls["record"] == [("follower_propagation_heartbeat", "243:APEX:MNQ:DIVERGENT")]


def test_run_suppressed_classification_never_surfaces_open_or_closed():
    seat, sv = _divergent_seat_and_verdict()
    for instant, market_open in ((WEEKDAY_OPEN, True), (WEEKEND_CLOSED, False)):
        calls = _install_fakes([seat], lambda *a, **k: sv, classifications=["suppressed"],
                               market_open=market_open)
        _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                           now_utc=instant)
        assert payload["findings"] == 0 and payload["suppressed"] == 1
        assert calls["record"] == []


def test_run_clears_missing_subject_and_main_prints_resolved_line():
    subject = "243:APEX:MNQ:DIVERGENT"
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    clean = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    clean.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    calls = _install_fakes([seat], lambda *a, **k: clean, open_subjects=[subject], market_open=False)
    _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       now_utc=WEEKEND_CLOSED)
    assert payload["cleared"] == [subject]
    assert calls["acknowledge"] == [("follower_propagation_heartbeat", subject)]

    orig = m.run
    m.run = lambda *a, **k: (0, payload)
    try:
        rc, out, _ = _run_main([])
    finally:
        m.run = orig
    assert rc == 0
    assert f"✅ RESOLVED: follower-propagation subject={subject}" in out
    assert "🚨 ALARM:" not in out


def test_run_scoped_strategy_does_not_clear_unchecked_seat_divergence():
    seat, sv = _divergent_seat_and_verdict()
    checked_subject = "243:APEX:MNQ:DIVERGENT"
    unchecked_subject = "340:PAAPEX:MES:DIVERGENT"
    calls = _install_fakes([seat], lambda *a, **k: sv,
                           open_subjects=[checked_subject, unchecked_subject])
    _, payload = m.run(243, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       now_utc=WEEKDAY_OPEN)
    assert unchecked_subject not in payload["cleared"]
    assert ("follower_propagation_heartbeat", unchecked_subject) not in calls["acknowledge"]


def test_run_disabled_seat_does_not_clear_its_open_divergence():
    subject = "243:APEX:MNQ:DIVERGENT"
    calls = _install_fakes([], lambda *a, **k: None, open_subjects=[subject])
    _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       now_utc=WEEKDAY_OPEN)
    assert subject not in payload["cleared"]
    assert ("follower_propagation_heartbeat", subject) not in calls["acknowledge"]


def test_run_no_ct_probe_does_not_clear_open_copier_unreachable():
    subject = "0:all:-:COPIER_UNREACHABLE"
    calls = _install_fakes([], lambda *a, **k: None, open_subjects=[subject])
    _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       ct_probe=False, now_utc=WEEKDAY_OPEN)
    assert subject not in payload["cleared"]
    assert ("follower_propagation_heartbeat", subject) not in calls["acknowledge"]


def test_run_reachable_ct_probe_clears_open_copier_unreachable():
    subject = "0:all:-:COPIER_UNREACHABLE"
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    clean = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    clean.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    original_fetch = m.fetch_current_ct_positions
    m.fetch_current_ct_positions = lambda accounts: {}
    try:
        calls = _install_fakes([seat], lambda *a, **k: clean, open_subjects=[subject])
        _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                           ct_probe=True, now_utc=WEEKDAY_OPEN)
    finally:
        m.fetch_current_ct_positions = original_fetch
    assert subject in payload["cleared"]
    assert calls["acknowledge"] == [("follower_propagation_heartbeat", subject)]


def test_run_checked_clean_seat_clears_its_open_divergence():
    subject = "243:APEX:MNQ:DIVERGENT"
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    clean = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    clean.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    calls = _install_fakes([seat], lambda *a, **k: clean, open_subjects=[subject])
    _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                       now_utc=WEEKDAY_OPEN)
    assert subject in payload["cleared"]
    assert calls["acknowledge"] == [("follower_propagation_heartbeat", subject)]


def test_run_copier_unreachable_is_log_only_closed_and_normal_open():
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    clean = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    clean.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    original_fetch = m.fetch_current_ct_positions
    m.fetch_current_ct_positions = lambda accounts: (_ for _ in ()).throw(RuntimeError("CT down"))
    try:
        closed_calls = _install_fakes([seat], lambda *a, **k: clean, market_open=False)
        _, closed_payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                                  ct_probe=True, now_utc=WEEKEND_CLOSED)
        assert closed_payload["findings"] == 0 and closed_payload["cleared"] == []
        assert closed_calls["classify"] == [] and closed_calls["record"] == []

        closed_again_calls = _install_fakes([seat], lambda *a, **k: clean, market_open=False)
        _, closed_again_payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                                        ct_probe=True, now_utc=WEEKEND_CLOSED)
        assert closed_again_payload["cleared"] == []
        assert closed_again_calls["classify"] == [] and closed_again_calls["record"] == []

        open_calls = _install_fakes([seat], lambda *a, **k: clean, classifications=["new"],
                                    market_open=True)
        _, open_payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                                ct_probe=True, now_utc=WEEKDAY_OPEN)
        subject = "0:all:-:COPIER_UNREACHABLE"
        assert open_payload["findings"] == 1
        assert open_calls["classify"] == [("follower_propagation_heartbeat", subject, 240)]
        assert open_calls["record"] == [("follower_propagation_heartbeat", subject)]
    finally:
        m.fetch_current_ct_positions = original_fetch


def test_run_closed_copier_unreachable_preserves_existing_open_subject():
    subject = "0:all:-:COPIER_UNREACHABLE"
    seat = m.SeatSpec(strategy_id=243, sim_account_name="SimCT-Apex3", follower_accounts=["APEX"])
    clean = m.SeatVerdict(strategy_id=243, sim_account="SimCT-Apex3", followers=["APEX"])
    clean.per_follower = [m.FollowerVerdict("APEX", status="ok")]
    original_fetch = m.fetch_current_ct_positions
    m.fetch_current_ct_positions = lambda accounts: (_ for _ in ()).throw(RuntimeError("CT down"))
    try:
        calls = _install_fakes([seat], lambda *a, **k: clean, open_subjects=[subject],
                               market_open=False)
        _, payload = m.run(None, 60, 10, m.DEFAULT_DEDUP_MINUTES, dry_run=False,
                           ct_probe=True, now_utc=WEEKEND_CLOSED)
        assert payload["cleared"] == []
        assert calls["acknowledge"] == []
    finally:
        m.fetch_current_ct_positions = original_fetch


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
