"""
Tests for scripts/link_roundtrip_fills.py (issue #505).

Pure-logic tests on plan_links_for_position + helpers — no DB, pollution-immune by
construction (no pandas / src.config imports).
"""

import os
import sys
import types
import importlib
import importlib.util
from datetime import datetime, timedelta

import pytest


def _require_real_sqlalchemy():
    """Return the REAL sqlalchemy module, evicting a sibling's MagicMock if suite-collection
    pollution installed one. `test_bar_export_alert.py` does `sys.modules.setdefault('sqlalchemy',
    MagicMock())` at import; alphabetical collection orders it before this file, so by the time
    the orchestration tests run, `from sqlalchemy import text` would otherwise return a mock whose
    str() is not SQL (the _FakeDB routes by SQL substring). Restoring the real module makes these
    tests pollution-immune AND authoritative on dora's real venv — not merely skipped (the
    graduated sibling-pollution gotcha). Skips only when sqlalchemy is genuinely absent."""
    sa = sys.modules.get("sqlalchemy")
    if sa is not None and not isinstance(sa, types.ModuleType):
        for k in [m for m in list(sys.modules) if m == "sqlalchemy" or m.startswith("sqlalchemy.")]:
            del sys.modules[k]
        sa = None
    if sa is None:
        try:
            sa = importlib.import_module("sqlalchemy")
        except Exception:
            pytest.skip("sqlalchemy not installed")
    try:
        if "SELECT 1" not in str(sa.text("SELECT 1")):  # deeper-mock guard
            for k in [m for m in list(sys.modules) if m == "sqlalchemy" or m.startswith("sqlalchemy.")]:
                del sys.modules[k]
            sa = importlib.import_module("sqlalchemy")
    except Exception:
        pytest.skip("sqlalchemy.text unusable")
    return sa


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "link_roundtrip_fills.py")
_spec = importlib.util.spec_from_file_location("link_roundtrip_fills_under_test", _MOD_PATH)
lk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lk)


O = datetime(2026, 6, 3, 16, 51, 5)   # opened_at
C = datetime(2026, 6, 3, 16, 53, 8)   # closed_at


def _pos(qty):
    return {"quantity": qty, "opened_at": O, "closed_at": C}


def _cand(cid, side, ts):
    return {"id": cid, "side": side, "nt_time": ts}


def test_norm_side_axis():
    assert lk._norm_side("Long") == "buy"
    assert lk._norm_side("Short") == "sell"
    assert lk._norm_side("Buy") == "buy"
    assert lk._norm_side("Sell") == "sell"
    assert lk._norm_side(None) == ""


def test_missing_close_leg_links_opposite_candidate():
    # Short position: entry leg "Short" already linked; the missing close leg is a "Long"
    # (buy-to-close) fill near closed_at. It should be linked.
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cand(6669, "Long", C)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == [6669]
    assert 6669 in consumed


def test_missing_open_leg_links_opposite_candidate():
    # Short position: only the close leg "Long" linked; missing open leg is a "Short" near
    # opened_at (this is the literal #505 position-3158 shape).
    consumed = set()
    linked = [{"side": "Long"}]
    cands = [_cand(6660, "Short", O)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == [6660]


def test_both_legs_present_links_nothing():
    consumed = set()
    linked = [{"side": "Short"}, {"side": "Long"}]
    cands = [_cand(999, "Long", C), _cand(998, "Short", O)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == []


def test_no_candidate_skips_no_link():
    consumed = set()
    linked = [{"side": "Short"}]      # missing the buy/close leg
    cands = [_cand(1, "Short", O)]    # only a same-side (sell) candidate -> no match
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == []


def test_consumed_fill_not_reused_across_positions():
    # One candidate, two positions each missing the same-side leg: only the first claims it.
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cand(42, "Long", C)]
    first = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    second = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert first == [42]
    assert second == []   # already consumed


def test_picks_nearest_in_time_candidate():
    # Two valid close-leg candidates; the one nearest closed_at wins.
    consumed = set()
    linked = [{"side": "Short"}]
    near = _cand(2, "Long", datetime(2026, 6, 3, 16, 53, 9))   # 1s after close
    far = _cand(3, "Long", datetime(2026, 6, 3, 16, 55, 0))    # ~2min after close
    out = lk.plan_links_for_position(_pos(-1), linked, [far, near], consumed)
    assert out == [2]


def test_far_candidate_beyond_max_delta_rejected():
    # Neighbor cross-link guard (PR #506 review): the only candidate sits >MAX_LEG_DELTA_SECS
    # from the leg's expected time (a likely neighbor-round-trip fill) -> NOT linked (the
    # round-trip stays uncomputable -> DEFER, never a wrong-fill link).
    from datetime import timedelta
    consumed = set()
    linked = [{"side": "Short"}]  # missing close leg (buy/Long), expected near C
    far_ts = C + timedelta(seconds=lk.MAX_LEG_DELTA_SECS + 60)
    out = lk.plan_links_for_position(_pos(-1), linked, [_cand(99, "Long", far_ts)], consumed)
    assert out == []
    assert 99 not in consumed


def test_candidate_within_max_delta_accepted():
    from datetime import timedelta
    consumed = set()
    linked = [{"side": "Short"}]
    near_ts = C + timedelta(seconds=lk.MAX_LEG_DELTA_SECS - 10)
    out = lk.plan_links_for_position(_pos(-1), linked, [_cand(77, "Long", near_ts)], consumed)
    assert out == [77]


def test_zero_quantity_position_links_nothing():
    consumed = set()
    out = lk.plan_links_for_position(_pos(0), [{"side": "Long"}], [_cand(1, "Short", O)], consumed)
    assert out == []


def test_long_position_legs():
    # Long position: open leg = buy (Long), close leg = sell (Short).
    consumed = set()
    linked = [{"side": "Long"}]                 # entry present
    cands = [_cand(7, "Short", C)]              # missing exit (sell/Short)
    out = lk.plan_links_for_position(_pos(1), linked, cands, consumed)
    assert out == [7]


# ═══════════════════════════════════════════════════════════════════════════════
# #508.2 — multi-contract / split-fill leg quantity-match (pure helpers)
# ═══════════════════════════════════════════════════════════════════════════════

def _cq(cid, side, ts, qty):
    """Candidate carrying a quantity (production shape)."""
    return {"id": cid, "side": side, "nt_time": ts, "quantity": qty}


def test_cand_qty_parsing():
    assert lk._cand_qty({"quantity": 2}) == 2
    assert lk._cand_qty({"quantity": -3}) == 3          # abs (short fills carry signed qty)
    assert lk._cand_qty({"quantity": None}) is None     # NULL -> disables quantity-match
    assert lk._cand_qty({}) is None                     # absent -> fallback path
    assert lk._cand_qty({"quantity": 0}) is None        # zero is not a usable leg quantity
    assert lk._cand_qty({"quantity": "bad"}) is None    # unparseable -> None


def test_assemble_single_nearest_when_no_quantity_and_single_contract():
    # No quantities anywhere AND leg_size==1 -> pre-#508 fallback: single NEAREST fill (the
    # bench 1-contract case). The pure-logic #505 tests (no quantity, 1-lot) take this path.
    elig = [(1.0, 11, None), (3.0, 12, None)]
    assert lk._assemble_leg_fills(elig, leg_size=1) == [11]


def test_assemble_no_quantity_multilot_defers():
    # No quantities AND leg_size>1 -> cannot assemble a multi-lot leg without quantities -> DEFER
    # (PR #510 review: single-nearest here would link 1 fill for a >1-lot leg = partial leg).
    elig = [(1.0, 11, None), (3.0, 12, None)]
    assert lk._assemble_leg_fills(elig, leg_size=2) == []


def test_assemble_multifill_exact_reconcile():
    # leg_size=2 filled as two 1-lot executions -> link BOTH (nearest-first order preserved).
    elig = [(1.0, 11, 1), (2.0, 12, 1)]
    assert lk._assemble_leg_fills(elig, leg_size=2) == [11, 12]


def test_assemble_multifill_partial_defers():
    # leg_size=2 but only one 1-lot fill available -> cannot complete -> DEFER (no partial leg).
    elig = [(1.0, 11, 1)]
    assert lk._assemble_leg_fills(elig, leg_size=2) == []


def test_assemble_multifill_overshoot_defers():
    # leg_size=2 but the only fill is 3 lots -> would overshoot -> DEFER (never over-link).
    elig = [(1.0, 11, 3)]
    assert lk._assemble_leg_fills(elig, leg_size=2) == []


def test_assemble_multifill_three_fills_exact_links_all():
    # leg_size=3 filled as 1+1+1, all in-window, sum==3 -> link ALL three, unambiguously.
    elig = [(1.0, 11, 1), (2.0, 12, 1), (3.0, 13, 1)]
    assert lk._assemble_leg_fills(elig, leg_size=3) == [11, 12, 13]


def test_assemble_extra_quantity_in_window_defers():
    # A neighbor round-trip's same-side fill sits in-window, so the eligible quantities sum to
    # MORE than leg_size -> ambiguous which subset is THIS leg -> DEFER (PR #510 review: never
    # greedily pick a subset, which could link a wrong fill and corrupt the round-trip price).
    elig = [(1.0, 11, 2), (2.0, 12, 9), (3.0, 13, 1)]   # sum 12 != leg_size 3
    assert lk._assemble_leg_fills(elig, leg_size=3) == []


def test_assemble_mixed_known_and_null_quantity_defers():
    # Forge CRITICAL (PR #510): a multi-lot leg with mixed known/NULL quantities must DEFER,
    # NOT fall back to single-nearest (that would link 1 fill for a >1-lot leg = partial leg
    # -> wrong weighted round-trip price -> corrupt T0/T1/T2 verdict).
    elig = [(1.0, 11, 1), (2.0, 12, None)]
    assert lk._assemble_leg_fills(elig, leg_size=3) == []
    # leg_size==1 with a mixed set is also ambiguous (a NULL-qty fill could be the leg) -> DEFER.
    assert lk._assemble_leg_fills([(1.0, 11, 1), (2.0, 12, None)], leg_size=1) == []


def test_plan_multifill_links_both_fills():
    # Short position, size 2: missing close leg (buy/Long) filled in two 1-lot executions.
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cq(201, "Long", datetime(2026, 6, 3, 16, 53, 9), 1),
             _cq(202, "Long", datetime(2026, 6, 3, 16, 53, 10), 1)]
    out = lk.plan_links_for_position(_pos(-2), linked, cands, consumed)
    assert sorted(out) == [201, 202]
    assert consumed == {201, 202}


def test_plan_multifill_partial_defers_and_does_not_consume():
    # Size 2 but only ONE 1-lot close fill present -> DEFER, and the lone fill is NOT consumed
    # (a later run, once the second fill lands, can complete the leg).
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cq(201, "Long", datetime(2026, 6, 3, 16, 53, 9), 1)]
    out = lk.plan_links_for_position(_pos(-2), linked, cands, consumed)
    assert out == []
    assert 201 not in consumed


def test_plan_quantity_present_overshoot_defers():
    # Size 1 leg, the only candidate is a 2-lot fill -> overshoot -> DEFER (no wrong-qty link).
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cq(201, "Long", C, 2)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == []
    assert 201 not in consumed


def test_plan_single_contract_quantity_path_still_links():
    # The common bench case: size 1, one 1-lot candidate WITH quantity -> links via the
    # quantity path (regression guard that adding quantities didn't break 1-contract).
    consumed = set()
    linked = [{"side": "Short"}]
    cands = [_cq(201, "Long", C, 1)]
    out = lk.plan_links_for_position(_pos(-1), linked, cands, consumed)
    assert out == [201]


# ═══════════════════════════════════════════════════════════════════════════════
# #508.3 — orchestration tests (run / verify_linkage / _link_fill) on a fake DB.
# Skipped where sqlalchemy is absent (the depless Mac py3.9); authoritative on dora's
# real engine venv. Pollution-immune: no pandas / src.config import.
# ═══════════════════════════════════════════════════════════════════════════════

class _Row(dict):
    """Row that satisfies _row_get's row._mapping.get / row.get / getattr probes."""
    @property
    def _mapping(self):
        return self


class _Res:
    def __init__(self, rows=None, rowcount=None):
        self._rows = rows or []
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows


class _Args:
    def __init__(self, apply=False, all=False, live=False, strategy_id=None, limit=None):
        self.apply = apply
        self.all = all
        self.live = live
        self.strategy_id = strategy_id
        self.limit = limit


# ═══════════════════════════════════════════════════════════════════════════════
# #546 — cohort role/status clause (pure, no DB). The live-seat extension.
# ═══════════════════════════════════════════════════════════════════════════════

def test_cohort_default_is_bench_pending_verifying():
    # Bare-script default UNCHANGED — backward-compatible (ISC-A1 no-regression).
    assert lk._cohort_role_clause(_Args()) == (
        "AND ls.role = 'bench' AND ls.execution_status IN ('pending','verifying')"
    )


def test_cohort_all_is_unrestricted():
    assert lk._cohort_role_clause(_Args(all=True)) == ""


def test_cohort_live_adds_live_keeps_bench_excludes_test():
    c = lk._cohort_role_clause(_Args(live=True))
    # bench arm preserved verbatim (so the live extension never narrows bench coverage)
    assert "ls.role = 'bench' AND ls.execution_status IN ('pending','verifying')" in c
    # live arm added with NO execution_status restriction (live seats are
    # pending/grandfathered/execution_verified, not pending/verifying)
    assert "ls.role = 'live'" in c
    live_arm = c.split("ls.role = 'live'")[1]
    assert "execution_status" not in live_arm
    # 'test' role is NEVER pulled in by --live (only --all is unrestricted)
    assert "'test'" not in c
    # Forge CRITICAL-2: the live arm carries a closed_at settle margin so the linker stays off
    # fills the live executor's reconciler/nt_recovery may still be writing (funded, overnight).
    assert "lp.closed_at < NOW() - INTERVAL" in live_arm
    assert lk.LIVE_SETTLE_MARGIN in live_arm
    # The settle margin gates the LIVE arm only — bench keeps its no-margin behavior.
    assert "lp.closed_at" not in c.split("ls.role = 'live'")[0]


def test_cohort_live_arm_parenthesized_for_precedence():
    # Forge / pr-test LOW: the bench-AND-status / live-AND-margin groups must each be wrapped so
    # AND/OR precedence binds the status to bench and the margin to live, not across the OR.
    c = lk._cohort_role_clause(_Args(live=True))
    assert c == (
        "AND ((ls.role = 'bench' AND ls.execution_status IN ('pending','verifying')) "
        f"OR (ls.role = 'live' AND lp.closed_at < NOW() - INTERVAL '{lk.LIVE_SETTLE_MARGIN}'))"
    )


def test_cohort_all_overrides_live():
    # --all is the widest; it dominates --live (returns the unrestricted clause).
    assert lk._cohort_role_clause(_Args(all=True, live=True)) == ""


class _FakeDB:
    """Routes the linker's SQL by substring. Candidates carry a mutable `_matched` flag so
    the WHERE matched_position_id IS NULL guard + idempotency are faithfully modeled."""

    def __init__(self, positions, anchors, candidates):
        self.positions = positions          # list[_Row(pos_id, quantity, opened_at, closed_at)]
        self.anchors = anchors              # dict pos_id -> list[_Row(id, account, instrument, side, nt_time)]
        self.candidates = candidates        # list[_Row(id, side, price, quantity, nt_time, account, instrument)]
        for c in self.candidates:
            c.setdefault("_matched", None)
        self.committed = False
        self.update_calls = 0

    def _linked_for(self, pos_id):
        merged = list(self.anchors.get(pos_id, []))
        merged += [c for c in self.candidates if c.get("_matched") == pos_id]
        return merged

    def execute(self, stmt, params=None):
        sql = " ".join(str(stmt).split())
        p = params or {}
        if "FROM live_positions lp" in sql:                      # _load_target_positions
            rows = list(self.positions)
            # Model the EXISTS(>=1 linked fill) gate faithfully (#1853 test fidelity): a
            # closed position with NO linked fill is NOT cohort-visible (no anchor to
            # derive account/instrument from). In prod this gate is what makes a position
            # that receives its FIRST reconciler link MID-RUN invisible to run()'s
            # snapshot yet visible to verify's re-load.
            rows = [pos for pos in rows if self._linked_for(pos["pos_id"])]
            # #868 single-leg-only filter: model the SQL that excludes COMPLETE positions (both a
            # buy- and a sell-normalized linked leg) when the real query carries it, so the
            # orchestration tests exercise the incremental cohort exactly as prod would. Keyed on
            # BOTH bucket literals (wrapper-agnostic re TRIM/LOWER) so a typo/removal of either the
            # buy OR the sell bucket in the real clause reverts this to no-filter and trips the
            # exclusion tests below (closes the "sell-bucket typo passes" fidelity gap).
            if "IN ('buy','long','b')" in sql:
                assert "IN ('sell','short','s')" in sql, "single-leg clause lost its sell bucket"
                rows = [pos for pos in rows
                        if not ({"buy", "sell"} <=
                                {lk._norm_side(f.get("side")) for f in self._linked_for(pos["pos_id"])})]
            return _Res(rows=rows)
        if "WHERE matched_position_id = :pid" in sql:            # _linked_fills
            return _Res(rows=self._linked_for(p["pid"]))
        if "matched_position_id IS NULL" in sql and sql.startswith("SELECT"):  # _candidate_fills
            ws, we = p["ws"], p["we"]
            # #546 provenance gate: model the `classification = 'matched_order'` filter when the
            # real SQL carries it. A candidate with no explicit classification defaults to
            # 'matched_order' (so the pre-#546 tests, whose candidates are all legit legs, still
            # pass); a candidate tagged e.g. 'possibly_external' is excluded exactly as prod would.
            require_matched_order = "classification = 'matched_order'" in sql
            rows = [c for c in self.candidates
                    if c.get("_matched") is None
                    and str(c["account"]).lower() == str(p["account"]).lower()
                    and c["instrument"] == p["instrument"]
                    and ws <= c["nt_time"] <= we
                    and (not require_matched_order
                         or str(c.get("classification", "matched_order")) == "matched_order")]
            return _Res(rows=rows)
        if sql.startswith("UPDATE nt_executions"):               # _link_fill (scoped, guarded)
            self.update_calls += 1
            fid, pid = p["fid"], p["pid"]
            cand = next((c for c in self.candidates if c["id"] == fid), None)
            if cand is None or cand.get("_matched") is not None:
                return _Res(rowcount=0)                          # IS NULL guard catches nothing
            cand["_matched"] = pid
            return _Res(rowcount=1)
        raise AssertionError("unexpected SQL in fake DB: " + sql)

    def commit(self):
        self.committed = True


def _mk_short_pos_missing_close(pos_id=10, qty=-1):
    """Short position with only its open (Short) leg anchored; close (Long) leg unlinked."""
    pos = _Row(pos_id=pos_id, quantity=qty, opened_at=O, closed_at=C)
    anchor = _Row(id=900 + pos_id, account="SimCT-X", instrument="MNQ", side="Short", nt_time=O)
    return pos, {pos_id: [anchor]}


def test_link_fill_single_row_guard_raises_on_zero():
    _require_real_sqlalchemy()
    class _ZeroDB:
        def execute(self, *a, **k):
            return _Res(rowcount=0)
    with pytest.raises(RuntimeError, match="touched 0 rows"):
        lk._link_fill(_ZeroDB(), fill_id=5, pos_id=10)


def test_link_fill_single_row_guard_raises_on_multi():
    _require_real_sqlalchemy()
    class _TwoDB:
        def execute(self, *a, **k):
            return _Res(rowcount=2)
    with pytest.raises(RuntimeError, match="touched 2 rows"):
        lk._link_fill(_TwoDB(), fill_id=5, pos_id=10)


def test_link_fill_unknown_rowcount_raises():
    _require_real_sqlalchemy()
    class _NoneDB:
        def execute(self, *a, **k):
            return _Res(rowcount=None)
    with pytest.raises(RuntimeError, match="unknown rowcount"):
        lk._link_fill(_NoneDB(), fill_id=5, pos_id=10)


def test_run_dry_run_does_not_commit_or_update():
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=False))
    assert res["planned_links"] == 1
    assert res["applied_links"] == 0
    assert db.committed is False
    assert cand["_matched"] is None         # nothing written in dry-run


def test_run_skips_non_matched_order_contaminant_fill():
    # Forge CRITICAL-1: a funded-account external fill (classification='possibly_external') that
    # is opposite-side, same qty, in-window must NOT be linked — _candidate_fills excludes it via
    # the classification='matched_order' provenance gate, so the position stays single-leg (DEFER)
    # rather than getting a fabricated round-trip price. The ONLY difference from
    # test_run_apply_commits_and_links is the candidate's classification.
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X",
                instrument="MNQ", classification="possibly_external")
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 0          # external fill never bound as a leg
    assert res["skipped_no_candidate"] == 1   # position correctly DEFERs (no eligible candidate)
    assert cand["_matched"] is None           # the contaminant is left untouched


def test_run_links_matched_order_fill_with_explicit_classification():
    # Companion to the above: the SAME shape but classification='matched_order' (the real leg)
    # IS linked — proves the gate accepts legit legs, not just that it rejects contaminants.
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X",
                instrument="MNQ", classification="matched_order")
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 1
    assert cand["_matched"] == 10


def test_run_apply_commits_and_links():
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 1
    assert res["positions_completed"] == 1
    assert db.committed is True
    assert cand["_matched"] == 10


def test_run_idempotent_second_apply_no_relink():
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    lk.run(db, _Args(apply=True))
    calls_after_first = db.update_calls
    res2 = lk.run(db, _Args(apply=True))    # both legs now present -> nothing to do
    assert res2["planned_links"] == 0
    assert db.update_calls == calls_after_first   # no second UPDATE on the already-linked fill


def test_run_does_not_steal_already_linked_fill():
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    # The only same-side candidate is already matched to ANOTHER position -> not eligible.
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X",
                instrument="MNQ", _matched=999)
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 0
    assert res["skipped_no_candidate"] == 1
    assert cand["_matched"] == 999          # untouched


def test_run_multifill_links_all_legs():
    _require_real_sqlalchemy()
    pos = _Row(pos_id=20, quantity=-2, opened_at=O, closed_at=C)
    anchor = _Row(id=920, account="SimCT-X", instrument="MNQ", side="Short", nt_time=O)
    c1 = _Row(id=701, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    c2 = _Row(id=702, side="Long", price=100.5, quantity=1,
              nt_time=datetime(2026, 6, 3, 16, 53, 9), account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], {20: [anchor]}, [c1, c2])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 2        # both 1-lot fills of the 2-lot leg linked
    assert res["positions_completed"] == 1
    assert c1["_matched"] == 20 and c2["_matched"] == 20


def test_verify_linkage_passes_when_no_fixable_residual():
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    # After a successful apply, the close fill is matched -> both legs present -> no residual.
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    lk.run(db, _Args(apply=True))
    assert lk.verify_linkage(db, _Args(apply=True)) is True


def test_verify_linkage_fails_when_fixable_residual():
    _require_real_sqlalchemy()
    # A single-leg position WITH a linkable candidate that was never applied -> audit FAILS.
    pos, anchors = _mk_short_pos_missing_close()
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    assert lk.verify_linkage(db, _Args(apply=True)) is False


def test_verify_linkage_uses_quantity_parity_with_apply():
    # PR #510 parity fix: verify_linkage MUST build cand_dicts WITH quantity, exactly like run().
    # A leg_size=1 position whose only candidate is an over-sized (qty=5) fill is correctly
    # DEFERRED by run() (sum 5 != 1). If verify dropped quantity it would see qty=None ->
    # all-None+leg_size==1 -> single-nearest -> count it residual_fixable -> a FALSE nightly
    # FAILED alarm. With parity, verify also DEFERS -> no residual -> True.
    pos, anchors = _mk_short_pos_missing_close()        # quantity=-1, leg_size=1
    cand = _Row(id=700, side="Long", price=100.0, quantity=5, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 0                    # run DEFERS the oversized fill
    assert lk.verify_linkage(db, _Args(apply=True)) is True   # verify agrees (no false alarm)


def test_run_skips_position_with_null_anchor_fields():
    # Defensive skip (run line ~328): an anchor fill with NULL account/instrument cannot derive
    # the candidate window -> the position is skipped, not crashed.
    _require_real_sqlalchemy()
    pos = _Row(pos_id=30, quantity=-1, opened_at=O, closed_at=C)
    anchor = _Row(id=930, account=None, instrument=None, side="Short", nt_time=O)   # null fields
    cand = _Row(id=703, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], {30: [anchor]}, [cand])
    res = lk.run(db, _Args(apply=True))                 # must not raise
    assert res["applied_links"] == 0
    assert cand["_matched"] is None


def test_verify_linkage_returns_false_on_db_error():
    # verify_linkage is fail-safe: any exception -> False (so a DB hiccup FAILEDs loudly rather
    # than silently passing the audit).
    _require_real_sqlalchemy()
    class _BoomDB:
        def execute(self, *a, **k):
            raise RuntimeError("simulated DB connection drop")
    assert lk.verify_linkage(_BoomDB(), _Args(apply=True)) is False


# ═══════════════════════════════════════════════════════════════════════════════
# #868 — incremental cohort (single-leg-only SQL filter) + resumable chunked commit.
# ═══════════════════════════════════════════════════════════════════════════════

def test_load_target_positions_excludes_complete_positions():
    # #868 PRIMARY: a both-legs-linked (COMPLETE) round-trip is excluded at the SQL layer; only
    # single-leg positions (real work) are loaded, so the nightly loop never re-scans the ~99%
    # of history that is already fully linked (the cause of the 900s timeout).
    _require_real_sqlalchemy()
    complete = _Row(pos_id=1, quantity=-1, opened_at=O, closed_at=C)
    single = _Row(pos_id=2, quantity=-1, opened_at=O, closed_at=C)
    anchors = {
        1: [_Row(id=901, account="SimCT-X", instrument="MNQ", side="Short", nt_time=O),
            _Row(id=902, account="SimCT-X", instrument="MNQ", side="Long", nt_time=C)],   # both legs
        2: [_Row(id=903, account="SimCT-X", instrument="MNQ", side="Short", nt_time=O)],   # single leg
    }
    db = _FakeDB([complete, single], anchors, [])
    rows = lk._load_target_positions(db, _Args(live=True))
    assert sorted(r["pos_id"] for r in rows) == [2]   # complete pos 1 excluded; single-leg pos 2 kept


def test_load_target_positions_keeps_two_same_side_leg_as_single():
    # #868 ISC: the predicate keys on DISTINCT NORMALIZED sides, not fill count. A 2-lot open filled
    # in two Short executions (close leg still missing) is genuinely single-leg and MUST stay — a
    # naive "COUNT(linked) >= 2 == complete" would wrongly drop it and permanently skip a real gap.
    _require_real_sqlalchemy()
    pos = _Row(pos_id=5, quantity=-2, opened_at=O, closed_at=C)
    anchors = {5: [_Row(id=910, account="SimCT-X", instrument="MNQ", side="Short", nt_time=O),
                   _Row(id=911, account="SimCT-X", instrument="MNQ", side="short", nt_time=O)]}  # both sell-normalized
    db = _FakeDB([pos], anchors, [])
    rows = lk._load_target_positions(db, _Args(live=True))
    assert [r["pos_id"] for r in rows] == [5]


def test_run_chunked_commit_flushes_progress():
    # #868 RESUMABLE: with more completed positions than COMMIT_CHUNK_POSITIONS, run() commits
    # mid-loop (>= chunk commit + final) so a mid-run timeout keeps applied links — not the single
    # end-of-loop commit whose SIGTERM rolls back the whole run (the zero-progress cliff).
    _require_real_sqlalchemy()
    from datetime import timedelta
    n = lk.COMMIT_CHUNK_POSITIONS + 5
    positions, anchors, cands = [], {}, []
    for i in range(n):
        off = timedelta(minutes=10 * i)                       # space windows so each candidate is isolated
        o_i, c_i, pid = O + off, C + off, 1000 + i
        positions.append(_Row(pos_id=pid, quantity=-1, opened_at=o_i, closed_at=c_i))
        anchors[pid] = [_Row(id=5000 + i, account="SimCT-X", instrument="MNQ", side="Short", nt_time=o_i)]
        cands.append(_Row(id=6000 + i, side="Long", price=100.0, quantity=1, nt_time=c_i,
                          account="SimCT-X", instrument="MNQ"))
    db = _FakeDB(positions, anchors, cands)
    res = lk.run(db, _Args(apply=True, live=True))
    assert res["positions_completed"] == n
    assert res["applied_links"] == n
    assert res["commits"] >= 2            # >= 1 chunk commit + the final commit (not a single end commit)


def test_single_leg_clause_locks_both_normalized_buckets():
    # #868 (Forge fidelity LOW): lock the SQL constant so a typo/removal of EITHER normalized
    # side bucket is caught by a direct assertion (the _FakeDB can't execute real SQL). TRIM
    # mirrors _norm_side's .strip(); the NOT(buy-EXISTS AND sell-EXISTS) shape is the "complete"
    # test.
    c = lk._SINGLE_LEG_ONLY_CLAUSE
    assert "TRIM(LOWER(ne.side)) IN ('buy','long','b')" in c
    assert "TRIM(LOWER(ne.side)) IN ('sell','short','s')" in c
    assert c.strip().startswith("AND NOT (")
    assert c.count("EXISTS") == 2


def test_load_target_positions_null_side_included():
    # #868 edge: a linked fill with NULL side normalizes to neither bucket (LOWER(NULL)->NULL,
    # _norm_side(None)->'') so the position is NOT complete -> stays IN the cohort (safe-include,
    # consistent between SQL and Python). Locks the NULL-side behavior both reviewers noted untested.
    _require_real_sqlalchemy()
    pos = _Row(pos_id=7, quantity=-1, opened_at=O, closed_at=C)
    anchors = {7: [_Row(id=940, account="SimCT-X", instrument="MNQ", side=None, nt_time=O)]}
    db = _FakeDB([pos], anchors, [])
    rows = lk._load_target_positions(db, _Args(live=True))
    assert [r["pos_id"] for r in rows] == [7]


def test_run_chunked_commit_exact_boundary():
    # #868 (Engineer LOW): exactly COMMIT_CHUNK_POSITIONS completions -> the chunk commit fires
    # on the boundary AND the final commit runs -> commits == 2 (guards an off-by-one in the reset).
    _require_real_sqlalchemy()
    from datetime import timedelta
    n = lk.COMMIT_CHUNK_POSITIONS
    positions, anchors, cands = [], {}, []
    for i in range(n):
        off = timedelta(minutes=10 * i)
        o_i, c_i, pid = O + off, C + off, 2000 + i
        positions.append(_Row(pos_id=pid, quantity=-1, opened_at=o_i, closed_at=c_i))
        anchors[pid] = [_Row(id=8000 + i, account="SimCT-X", instrument="MNQ", side="Short", nt_time=o_i)]
        cands.append(_Row(id=9000 + i, side="Long", price=100.0, quantity=1, nt_time=c_i,
                          account="SimCT-X", instrument="MNQ"))
    db = _FakeDB(positions, anchors, cands)
    res = lk.run(db, _Args(apply=True, live=True))
    assert res["positions_completed"] == n
    assert res["commits"] == 2            # one chunk commit ON the boundary + the final commit


def test_run_small_cohort_single_commit():
    # #868 regression: below the chunk threshold, run() still commits exactly once (no behavior
    # change vs the historical single end-of-loop commit for the small real-world cohort).
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close()
    cand = _Row(id=700, side="Long", price=100.0, quantity=1, nt_time=C, account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 1
    assert res["commits"] == 1


# ═══════════════════════════════════════════════════════════════════════════════
# #1853 — verify audits the EXAMINED set + fixpoint re-pass for DEFERRED positions.
# Production trigger: 2026-09-08 the live reconciler linked first legs for 7 bench
# positions MID-RUN (between run()'s cohort snapshot and verify's re-load) -> verify
# flagged 7 positions run() never examined -> exit 1 -> whole nightly batch FAILED ->
# CRITICAL alert. 2026-09-09 (ralph-live 22:35): a qty-ambiguous position was DEFERRED,
# a later position consumed its competing neighbor fill, and the single pass never
# revisited -> verify FAILED the batch on the run's own artifacts.
# ═══════════════════════════════════════════════════════════════════════════════

def test_verify_scoped_to_examined_ids_ignores_mid_run_cohort_additions():
    # Path A (2026-09-08): position 7 has NO linked fill when run() takes its snapshot
    # (fails the EXISTS gate -> NOT in the cohort -> never examined). The 60s reconciler
    # links its first leg mid-run, so verify's re-load sees it as single-leg WITH a
    # linkable candidate. Scoped to run()'s examined_ids, verify must NOT count it
    # (next run's work) — the unscoped legacy audit flags it and FAILEDs the batch.
    _require_real_sqlalchemy()
    pos10, anchors10 = _mk_short_pos_missing_close(pos_id=10)
    pos7 = _Row(pos_id=7, quantity=-1, opened_at=O - timedelta(hours=1),
                closed_at=C - timedelta(hours=1))
    cand10 = _Row(id=710, side="Long", price=100.0, quantity=1, nt_time=C,
                  account="SimCT-X", instrument="MNQ")
    cand7 = _Row(id=707, side="Long", price=101.0, quantity=1, nt_time=C - timedelta(hours=1),
                 account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos10, pos7], anchors10, [cand10, cand7])
    res = lk.run(db, _Args(apply=True))
    assert res["examined_ids"] == {10}      # pos7 invisible: no linked fill yet
    assert res["applied_links"] == 1
    assert cand10["_matched"] == 10
    # ...the reconciler links pos 7's first leg AFTER run()'s snapshot:
    anchors10[7] = [_Row(id=970, account="SimCT-X", instrument="MNQ", side="Short",
                         nt_time=O - timedelta(hours=1))]
    # Scoped audit passes; the not-examined addition is reported and deferred:
    assert lk.verify_linkage(db, _Args(apply=True), res["examined_ids"]) is True
    # Legacy unscoped call WOULD flag it — documents exactly what the scoping removes
    # (kept as documentation of the pre-#1853 false alarm, not a contract).
    assert lk.verify_linkage(db, _Args(apply=True), None) is False


def test_verify_scoped_still_fails_examined_linkable_residual():
    # Grok-review nit (#1853 PR): the scoping must NOT blunt the audit into an
    # always-pass. A position run() DID examine but left unlinked with a linkable
    # candidate (here: dry-run examine, then audit) must STILL fail verify.
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close(pos_id=12)
    cand = _Row(id=712, side="Long", price=100.0, quantity=1, nt_time=C,
                account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [cand])
    res = lk.run(db, _Args(apply=False))        # examines 12, applies nothing
    assert res["examined_ids"] == {12}
    assert res["planned_links"] == 1            # candidate was linkable
    assert lk.verify_linkage(db, _Args(apply=True), res["examined_ids"]) is False


def test_run_repass_links_deferred_position_after_own_link_resolves_ambiguity():
    # Path B (2026-09-09, pos 18048): two same-side qty-1 fills in-window -> DEFER (sum 2
    # != leg_size 1); a LATER position consumes the competing neighbor fill; the run's
    # fixpoint re-pass must now link the remaining unambiguous fill to the earlier
    # position. Geometry mirrors the dense-session shape: pos 48's close target sees both
    # fills within MAX_LEG_DELTA_SECS (ambiguous); pos 59's close target sees only 863
    # within it (835 is 121s away — outside), so 59 links 863 unambiguously.
    _require_real_sqlalchemy()
    early = _Row(pos_id=48, quantity=-1, opened_at=O, closed_at=C)
    late = _Row(pos_id=59, quantity=-1,
                opened_at=datetime(2026, 6, 3, 16, 55, 0),
                closed_at=datetime(2026, 6, 3, 16, 55, 9))
    anchor_early = _Row(id=948, account="SimCT-X", instrument="MNQ", side="Short", nt_time=O)
    anchor_late = _Row(id=959, account="SimCT-X", instrument="MNQ", side="Short",
                       nt_time=datetime(2026, 6, 3, 16, 55, 0))
    leg_early = _Row(id=835, side="Long", price=100.0, quantity=1, nt_time=C,
                     account="SimCT-X", instrument="MNQ")
    neighbor = _Row(id=863, side="Long", price=100.2, quantity=1,
                    nt_time=datetime(2026, 6, 3, 16, 55, 7), account="SimCT-X", instrument="MNQ")
    db = _FakeDB([early, late], {48: [anchor_early], 59: [anchor_late]}, [leg_early, neighbor])
    res = lk.run(db, _Args(apply=True))
    # Main pass: 48 DEFERs (two eligible fills, sum 2 != 1, none consumed); 59 links
    # its unambiguous candidate 863. Re-pass: 48's ambiguity is resolved -> links 835.
    assert res["applied_links"] == 2
    assert res["positions_completed"] == 2
    assert neighbor["_matched"] == 59
    assert leg_early["_matched"] == 48
    assert lk.verify_linkage(db, _Args(apply=True), res["examined_ids"]) is True


def test_run_repass_does_not_touch_genuinely_unfixable_defers():
    # The re-pass must NOT convert the #503 no-candidate class into a link: a deferred
    # position whose only candidate is contaminant/oversized stays DEFERRED after the
    # re-pass (and the oversized qty=5 fill is not consumed by anyone).
    _require_real_sqlalchemy()
    pos, anchors = _mk_short_pos_missing_close(pos_id=11)
    oversized = _Row(id=705, side="Long", price=100.0, quantity=5, nt_time=C,
                     account="SimCT-X", instrument="MNQ")
    db = _FakeDB([pos], anchors, [oversized])
    res = lk.run(db, _Args(apply=True))
    assert res["applied_links"] == 0
    assert res["skipped_no_candidate"] == 1
    assert oversized["_matched"] is None


def test_run_repass_dry_run_plans_but_does_not_apply():
    _require_real_sqlalchemy()
    early = _Row(pos_id=48, quantity=-1, opened_at=O, closed_at=C)
    late = _Row(pos_id=59, quantity=-1,
                opened_at=datetime(2026, 6, 3, 16, 55, 0),
                closed_at=datetime(2026, 6, 3, 16, 55, 9))
    anchor_early = _Row(id=948, account="SimCT-X", instrument="MNQ", side="Short", nt_time=O)
    anchor_late = _Row(id=959, account="SimCT-X", instrument="MNQ", side="Short",
                       nt_time=datetime(2026, 6, 3, 16, 55, 0))
    leg_early = _Row(id=835, side="Long", price=100.0, quantity=1, nt_time=C,
                     account="SimCT-X", instrument="MNQ")
    neighbor = _Row(id=863, side="Long", price=100.2, quantity=1,
                    nt_time=datetime(2026, 6, 3, 16, 55, 7), account="SimCT-X", instrument="MNQ")
    db = _FakeDB([early, late], {48: [anchor_early], 59: [anchor_late]}, [leg_early, neighbor])
    res = lk.run(db, _Args(apply=False))
    assert res["planned_links"] == 2      # 59's main-pass link + 48's re-pass link
    assert res["applied_links"] == 0
    assert db.committed is False
    assert leg_early["_matched"] is None and neighbor["_matched"] is None


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
