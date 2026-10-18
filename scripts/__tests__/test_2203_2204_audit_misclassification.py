"""#2203 / #2204 — post-market audit misclassification fixes.

#2203: sid 1308 is enabled but NOT entry-eligible (live_strategy_entry_eligible
= false), so the executor never loads it. Its BT>live gap must surface as an
explained miss (`top_gate=entry_ineligible:<codes>`), never as Category I.

#2204: sid 1264's phantom on 2026-10-15 rested on stale parity bars and on a
max_positions window derived from a still-open (unreconciled) position. Either
condition downgrades F_BUG_PHANTOM_TRADES to G_DATA_QUALITY_DEGRADED; fresh
data with closed positions stays F_BUG.

Run under the engine venv:
    engine/.venv/bin/python -m pytest scripts/__tests__/test_2203_2204_audit_misclassification.py -q
"""
import importlib.util
import os
import sys
from datetime import date, datetime
from unittest import mock

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "pma_2203", os.path.join(_SCRIPTS, "post_market_audit.py")
)
pma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pma)

DAY = date(2026, 10, 14)
GATE_1308 = "entry_ineligible:edge_rejected,execution_verification_pending"


# ── #2203: eligibility read (same DB contract as the executor) ───────────


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.sql = None
        self.closed = False

    def execute(self, statement, params=None):
        self.sql = str(statement)
        return _FakeResult(self.rows)

    def close(self):
        self.closed = True


def test_loader_uses_executor_eligibility_function_and_only_false_is_ineligible():
    db = _FakeDb([
        (1308, False, {"gate_codes": ["edge_rejected", "execution_verification_pending"],
                       "authorization_state": "revoked"}),
        (7, True, {"gate_codes": []}),
        (8, None, None),  # ambiguous → stays alerting
        (9, False, '{"gate_codes": [], "authorization_state": "revoked"}'),
    ])
    gates = pma.load_entry_ineligible_strategy_gates(db, [1308, 7, 8, 9])
    assert "live_strategy_entry_eligible(ls.id)" in db.sql
    assert "ls.role = 'live'" in db.sql and "ls.is_enabled = TRUE" in db.sql
    assert gates == {1308: GATE_1308, 9: "entry_ineligible:authorization_revoked"}


def test_resolver_skips_live_activity_and_fails_loud_on_read_error():
    db = _FakeDb([(1308, False, {"gate_codes": ["edge_rejected"]}),
                  (55, False, {"gate_codes": ["edge_rejected"]})])
    gates, note = pma.resolve_entry_ineligible_strategy_gates(
        lambda: db, [(1308,), (55,)], active_strategy_ids={55},
    )
    assert gates == {1308: "entry_ineligible:edge_rejected"} and note is None
    assert db.closed

    class _Broken:
        def execute(self, *a, **k):
            raise RuntimeError("function live_strategy_entry_eligible does not exist")

        def close(self):
            pass

    gates, note = pma.resolve_entry_ineligible_strategy_gates(
        _Broken, [(1308,)], active_strategy_ids=set(),
    )
    assert gates == {} and "unavailable" in note


# ── #2203: signal parity / Category I ────────────────────────────────────


def _parity(strats, bt_counts, gates, emits=None):
    log_info = {"signal_emit_by_strategy": emits or {},
                "suppression_gates_by_strategy": {}}
    with mock.patch.object(pma, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        return pma.compute_signal_parity(
            strats=strats, pos_map={}, log_info=log_info,
            bench_strategy_ids=set(), target_date=DAY, run_backtests=True,
            bt_entry_counts=bt_counts, entry_ineligible_gates=gates,
        )


STRATS = [(1308, "bb_squeeze", "CL.v.0", "{}", "SimCT-1"),
          (7, "orb", "ES.v.0", "{}", "SimCT-2")]


def test_ineligible_but_enabled_is_explained_and_not_category_i():
    records = _parity(STRATS, {1308: 4, 7: 4}, {1308: GATE_1308})
    by_sid = {r["strategy_id"]: r for r in records}
    assert by_sid[1308]["entry_ineligible"] is True
    assert by_sid[1308]["top_gate"] == GATE_1308
    assert by_sid[1308]["explainable"] is True
    lines, findings = pma.render_signal_parity(records)
    # 1308 never files; the genuinely divergent eligible seat 7 still does.
    assert [f["strategy_id"] for f in findings] == [7]
    text = "\n".join(lines)
    assert "id=1308" in text and GATE_1308 in text and "#2203" in text
    assert "disable it" in text  # ops hint retained
    with mock.patch.object(pma, "_resolve_telegram_creds") as creds:
        assert pma.send_hard_telegram_alert(
            [f for f in findings if f["strategy_id"] == 1308], DAY
        ) is False
        creds.assert_not_called()


def test_eligible_genuine_divergence_is_still_category_i():
    records = _parity(STRATS, {1308: 4, 7: 4}, {})
    _lines, findings = pma.render_signal_parity(records)
    assert sorted(f["strategy_id"] for f in findings) == [7, 1308]
    assert all(f["subkind"] == "expected_but_not_emitted" for f in findings)
    assert all(r["entry_ineligible"] is False for r in records)


def test_ineligible_seat_that_emitted_stays_loud():
    # Live emissions prove the executor loaded the seat → audit-time
    # ineligibility cannot explain the session.
    records = _parity(STRATS[:1], {1308: 4}, {1308: GATE_1308}, emits={1308: 1})
    assert records[0]["entry_ineligible"] is False
    _lines, findings = pma.render_signal_parity(records)
    assert findings and {f["strategy_id"] for f in findings} == {1308}
    assert any(f["subkind"] == "expected_but_not_emitted" for f in findings)


def _row(sid, cat_note="BT=4 > Live=0 (4 missing submission(s))"):
    return {"id": sid, "type": "bb_squeeze", "instr": "CL.v.0", "account": "SimCT-1",
            "explanation": cat_note, "live_count": 0, "live_trades": [], "bt_entries": None}


def test_classifier_category_i_rows_move_to_observations_but_j_hint_stays():
    categories = {
        "I_SUPPRESSION_DIVERGENCE": [_row(1308), _row(7)],
        "J_SEAT_NO_LIVE_ACCOUNT": [_row(1308, "enabled strategy on a seat with no live prop account")],
        "F_BUG_PHANTOM_TRADES": [],
    }
    obs = pma.extract_entry_ineligible_observations(categories, {1308: GATE_1308})
    assert [o["id"] for o in obs] == [1308]
    assert obs[0]["original_category"] == "I_SUPPRESSION_DIVERGENCE"
    assert obs[0]["top_gate"] == GATE_1308
    assert [r["id"] for r in categories["I_SUPPRESSION_DIVERGENCE"]] == [7]
    assert [r["id"] for r in categories["J_SEAT_NO_LIVE_ACCOUNT"]] == [1308]
    rollup = pma.summarize_category_rollup(categories)
    assert rollup["findings"] == 1


# ── #2204: phantom downgrade ─────────────────────────────────────────────

STRAT_1264 = (1264, "micro_scalp", "MGC.v.0", "{}", "SimCT-Goat-1")


def _fresh(_s, _d):
    return "fresh", "ok"


def _stale(_s, _d):
    return "stale", "DEGRADED:prior-session bars"


def test_stale_parity_bars_phantom_is_degraded_not_fbug():
    cat, expl = pma.downgrade_phantom_on_unattestable_evidence(
        "F_BUG_PHANTOM_TRADES", "1 live trades with 0 BT signals", STRAT_1264, DAY,
        open_window_suppressed=0, freshness_fn=_stale,
    )
    assert cat == "G_DATA_QUALITY_DEGRADED"
    assert "G_DATA_QUALITY_DEGRADED" in pma.NEEDS_REVIEW_CATS
    assert "PARITY BARS STALE" in expl and "F_BUG_PHANTOM_TRADES" in expl


def test_attested_fallback_stale_looking_phantom_without_open_window_stays_fbug():
    # #1661/#1671 exemption: the BT ran on attested exact live bars, so a stale
    # daily-parquet verdict does not make a real phantom unattestable.
    cat, expl = pma.downgrade_phantom_on_unattestable_evidence(
        "F_BUG_PHANTOM_TRADES", "1 live trades with 0 BT signals", STRAT_1264, DAY,
        open_window_suppressed=0, freshness_fn=_stale, live_attested_fallback=True,
    )
    assert cat == "F_BUG_PHANTOM_TRADES"
    assert expl == "1 live trades with 0 BT signals"
    # (b) still applies under attested fallback — covers the 1264 case.
    cat, _ = pma.downgrade_phantom_on_unattestable_evidence(
        "F_BUG_PHANTOM_TRADES", "x", STRAT_1264, DAY,
        open_window_suppressed=4, freshness_fn=_stale, live_attested_fallback=True,
    )
    assert cat == "G_DATA_QUALITY_DEGRADED"


def _ts(h, m):
    return datetime(2026, 10, 15, h, m)


def test_open_unreconciled_position_window_phantom_is_degraded():
    live = [{"action": "Buy", "opened_at": _ts(14, 25), "closed_at": None}]
    bt = [{"action": "Buy", "time": _ts(h, 0)} for h in (15, 16, 17, 18)]
    kept, note = pma.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=180)
    assert kept == [] and note
    n = pma.bt_entries_suppressed_by_open_live_window(bt, kept, live)
    assert n == 4
    cat, expl = pma.downgrade_phantom_on_unattestable_evidence(
        "F_BUG_PHANTOM_TRADES", "1 live trades with 0 BT signals", STRAT_1264, DAY,
        open_window_suppressed=n, freshness_fn=_fresh,
    )
    assert cat == "G_DATA_QUALITY_DEGRADED"
    assert "OPEN POSITION WINDOW" in expl


def test_fresh_bars_and_closed_positions_phantom_stays_fbug():
    live = [{"action": "Buy", "opened_at": _ts(14, 25), "closed_at": _ts(14, 55)}]
    bt = [{"action": "Buy", "time": _ts(14, 40)}, {"action": "Buy", "time": _ts(16, 0)}]
    kept, _note = pma.apply_position_window_to_bt_entries(bt, live, timing_tolerance_secs=180)
    n = pma.bt_entries_suppressed_by_open_live_window(bt, kept, live)
    assert n == 0  # suppression rested on a closed, bounded window only
    cat, expl = pma.downgrade_phantom_on_unattestable_evidence(
        "F_BUG_PHANTOM_TRADES", "1 live trades with 0 BT signals", STRAT_1264, DAY,
        open_window_suppressed=n, freshness_fn=_fresh,
    )
    assert cat == "F_BUG_PHANTOM_TRADES"
    assert expl == "1 live trades with 0 BT signals"


def test_non_phantom_categories_untouched():
    for c in ("F_BUG_EXTRA_TRADES", "I_SUPPRESSION_DIVERGENCE", "A_MATCH"):
        cat, _ = pma.downgrade_phantom_on_unattestable_evidence(
            c, "x", STRAT_1264, DAY, open_window_suppressed=3, freshness_fn=_stale,
        )
        assert cat == c


def test_unknown_freshness_does_not_downgrade():
    cat, _ = pma.downgrade_phantom_on_unattestable_evidence(
        "F_BUG_PHANTOM_TRADES", "x", STRAT_1264, DAY,
        freshness_fn=lambda _s, _d: ("unknown", "data_load_failed:OSError"),
    )
    assert cat == "F_BUG_PHANTOM_TRADES"
