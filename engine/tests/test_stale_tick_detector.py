"""Tests for issue #571 Ask #2 — stale-tick PREVENTION detector.

The detector compares the NT sim-master's per-instrument tick clock against the
executor's OWN live IBKR bar freshness and returns findings when NT is frozen
while IBKR is live. It is PURE + stdlib-only, so we load it by file path (no
`src` package resolution, no ib_async/pandas) — these run on any host.

Load-bearing behaviours pinned here:
  * ISC-4 fail-safe: a MISSING NT heartbeat is UNKNOWN, never stale (empty table
    before the addon deploys => ZERO findings).
  * IBKR reference must be PROVEN FRESH to attribute an NT freeze (quiet IBKR =>
    no finding).
  * ISC-5: tz-naive (DB TIMESTAMP) and tz-aware operands both handled — mixed
    inputs never raise TypeError.
  * ISC-6: root normalization ("GC 06-26" / "GC.v.0" -> "GC"), strict-> boundary.
"""
from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_MOD_PATH = Path(__file__).resolve().parents[1] / "src" / "live" / "stale_tick_detector.py"
_spec = importlib.util.spec_from_file_location("_t571_stale_tick_detector", _MOD_PATH)
_mod = importlib.util.module_from_spec(_spec)
# Register in sys.modules BEFORE exec so the frozen dataclass's __module__ lookup
# (dataclasses._is_type -> sys.modules.get(cls.__module__)) resolves (else a
# path-loaded module raises AttributeError on the dataclass with __future__ annotations).
sys.modules["_t571_stale_tick_detector"] = _mod
_spec.loader.exec_module(_mod)

detect_stale_ticks = _mod.detect_stale_ticks
normalize_root = _mod.normalize_root
canonical_nt_contract = _mod.canonical_nt_contract
StaleTickFinding = _mod.StaleTickFinding

NOW = datetime(2026, 7, 4, 15, 30, 0, tzinfo=timezone.utc)
NT_THRESH = 60.0
IBKR_FRESH = 60.0


def _ago(seconds: float, *, aware: bool = True) -> datetime:
    ts = NOW - timedelta(seconds=seconds)
    return ts if aware else ts.replace(tzinfo=None)


def _run(ibkr, nt):
    return detect_stale_ticks(
        now_utc=NOW,
        ibkr_last_bar_utc=ibkr,
        nt_last_tick_utc=nt,
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
    )


# ── normalize_root ──────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("GC 06-26", "GC"),
        ("MGC 08-26", "MGC"),
        ("GC.v.0", "GC"),
        ("MGC.v.0", "MGC"),
        ("gc.v.0", "GC"),
        ("  GC 06-26  ", "GC"),
        ("ES", "ES"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_root(raw, expected):
    assert normalize_root(raw) == expected


def test_micro_and_full_stay_distinct():
    # "GC" and "MGC" are different instruments — must not cross-attribute.
    assert normalize_root("GC 06-26") != normalize_root("MGC 06-26")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("SI SEP26", "SI 09-26"),
        ("SI 09-26", "SI 09-26"),
        ("GC AUG26", "GC 08-26"),
        ("MGC 1226", "MGC 12-26"),
        ("MGC 00-26", ""),
        ("MGC 13-26", ""),
        ("MGC 1-226", ""),
        ("MGC 12--26", ""),
        ("MGC 12-2²", ""),
        ("MGC ²²-26", ""),
        ("MGC 12-26 EXTRA", ""),
        ("GC", ""),
        (None, ""),
    ],
)
def test_canonical_nt_contract(raw, expected):
    assert canonical_nt_contract(raw) == expected


def test_canonical_nt_contract_equates_numeric_and_named_month_forms():
    assert canonical_nt_contract("MGC 12-26") == canonical_nt_contract("MGC DEC26")


# ── core stale detection ────────────────────────────────────────────────────

def test_stale_nt_while_ibkr_live_fires():
    # NT tick 120s old (> 60 threshold); IBKR bar 5s old (< 60 fresh) => suspect.
    findings = _run(
        ibkr={"GC.v.0": _ago(5)},
        nt={"GC 06-26": _ago(120)},
    )
    assert len(findings) == 1
    f = findings[0]
    assert f.root == "GC"
    assert f.instrument_id == "GC.v.0"
    assert f.nt_last_tick_age_s == pytest.approx(120.0)
    assert f.ibkr_bar_age_s == pytest.approx(5.0)


def test_fresh_nt_no_finding():
    # NT tick 10s old — fresh — no finding even though IBKR is live.
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={"GC 06-26": _ago(10)})
    assert findings == []


def test_missing_nt_heartbeat_is_unknown_never_stale():
    # ISC-4 fail-safe: the heartbeat table is EMPTY (addon not deployed) — the
    # detector must NOT fabricate a stale finding from absent data.
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={})
    assert findings == []


def test_missing_nt_heartbeat_for_this_root_only():
    # A heartbeat exists for another root but not GC — GC stays UNKNOWN.
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={"ES 06-26": _ago(120)})
    assert findings == []


def test_ibkr_not_fresh_cannot_attribute():
    # IBKR bar 5 min old — NOT proven fresh — even a stale NT tick yields nothing
    # (both feeds may be legitimately quiet: overnight, halt, IBKR's own drop).
    findings = _run(ibkr={"GC.v.0": _ago(300)}, nt={"GC 06-26": _ago(600)})
    assert findings == []


def test_ibkr_none_bar_cannot_attribute():
    # md_feed had no bar for the instrument -> None -> no reference -> no finding.
    findings = _run(ibkr={"GC.v.0": None}, nt={"GC 06-26": _ago(600)})
    assert findings == []


def test_nt_none_value_treated_as_missing():
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={"GC 06-26": None})
    assert findings == []


# ── ISC-6 boundary (strict >) ───────────────────────────────────────────────

def test_boundary_exactly_at_threshold_does_not_fire():
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={"GC 06-26": _ago(60.0)})
    assert findings == []  # strict > — exactly-at-threshold is not stale


def test_just_past_threshold_fires():
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={"GC 06-26": _ago(60.5)})
    assert len(findings) == 1


def test_ibkr_boundary_exactly_fresh_still_attributes():
    # IBKR age exactly at fresh-max is still "fresh" (age <= max passes).
    findings = _run(ibkr={"GC.v.0": _ago(60.0)}, nt={"GC 06-26": _ago(120)})
    assert len(findings) == 1


# ── ISC-5 tz-naive vs aware (graduated gotcha) ──────────────────────────────

def test_mixed_naive_and_aware_never_raises():
    # DB TIMESTAMP columns yield naive datetimes; md_feed strips tzinfo. Mixing a
    # naive NT ts with an aware IBKR ts (and an aware NOW) must not TypeError.
    findings = detect_stale_ticks(
        now_utc=NOW,  # aware
        ibkr_last_bar_utc={"GC.v.0": _ago(5, aware=False)},   # naive
        nt_last_tick_utc={"GC 06-26": _ago(120, aware=False)},  # naive
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
    )
    assert len(findings) == 1
    assert findings[0].root == "GC"


def test_naive_now_with_aware_data_never_raises():
    findings = detect_stale_ticks(
        now_utc=NOW.replace(tzinfo=None),  # naive now
        ibkr_last_bar_utc={"GC.v.0": _ago(5)},          # aware
        nt_last_tick_utc={"GC 06-26": _ago(120)},        # aware
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
    )
    assert len(findings) == 1


def test_future_nt_tick_is_fresh_not_stale():
    # Clock skew: NT tick timestamped 5s in the FUTURE — negative age — fresh.
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={"GC 06-26": NOW + timedelta(seconds=5)})
    assert findings == []


# ── join robustness ─────────────────────────────────────────────────────────

def test_nt_keyed_by_bare_root_joins():
    # Addon may report bare root "GC" instead of FullName — still joins.
    findings = _run(ibkr={"GC.v.0": _ago(5)}, nt={"GC": _ago(120)})
    assert len(findings) == 1


def test_multiple_heartbeats_same_root_keeps_freshest():
    # Observe-only root fallback: a live tick on ANY contract of the root proves
    # the root is not frozen -> the freshest wins -> no finding.
    findings = _run(
        ibkr={"GC.v.0": _ago(5)},
        nt={"GC 06-26": _ago(120), "GC 08-26": _ago(10)},
    )
    assert findings == []


def test_per_contract_lookup_does_not_let_back_month_mask_traded_contract():
    # Entry-gating passes an exact NT contract. On roll day, a fresh back-month
    # tick must not mask the traded/front contract's frozen tick.
    findings = detect_stale_ticks(
        now_utc=NOW,
        ibkr_last_bar_utc={"SI.v.0": _ago(5)},
        nt_last_tick_utc={"SI JUL26": _ago(120), "SI SEP26": _ago(10)},
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
        instrument_nt_contracts={"SI.v.0": "SI 07-26"},
    )
    assert len(findings) == 1
    assert findings[0].root == "SI"
    assert findings[0].nt_contract == "SI 07-26"


def test_per_contract_lookup_does_not_gate_stale_non_traded_contract():
    # Inverse roll-day guard: a stale old contract must not gate entries when the
    # current traded/front contract is fresh.
    findings = detect_stale_ticks(
        now_utc=NOW,
        ibkr_last_bar_utc={"SI.v.0": _ago(5)},
        nt_last_tick_utc={"SI JUL26": _ago(120), "SI SEP26": _ago(10)},
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
        instrument_nt_contracts={"SI.v.0": "SI 09-26"},
    )
    assert findings == []


def test_per_contract_duplicate_aliases_keep_freshest_same_contract():
    # The same contract can appear in numeric and month-name forms. Keep the
    # freshest same-contract heartbeat; otherwise insertion order could fabricate
    # a stale finding and phantom-block entries when the gate is enabled.
    findings = detect_stale_ticks(
        now_utc=NOW,
        ibkr_last_bar_utc={"SI.v.0": _ago(5)},
        nt_last_tick_utc={"SI SEP26": _ago(120), "SI 09-26": _ago(10)},
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
        instrument_nt_contracts={"SI.v.0": "SI 09-26"},
    )
    assert findings == []


def test_multiple_instruments_mixed():
    findings = _run(
        ibkr={"GC.v.0": _ago(5), "ES.v.0": _ago(5), "NQ.v.0": _ago(5)},
        nt={"GC 06-26": _ago(300), "ES 06-26": _ago(2), "NQ 06-26": _ago(120)},
    )
    roots = sorted(f.root for f in findings)
    assert roots == ["GC", "NQ"]  # ES is fresh; GC & NQ stale


# ── #1537: freeze-MODE classification ───────────────────────────────────────
# Two live NT anomalies produced the same `stale_tick_suspect` and needed
# opposite responses. These pin the discriminator against the real shapes
# measured on the money-path `nt_tick_heartbeats` table over 2026-07-20 → 08-10.

classify_stale_mode = _mod.classify_stale_mode
HeartbeatWindow = _mod.HeartbeatWindow
FREEZE_MODE_FROZEN = _mod.FREEZE_MODE_FROZEN
FREEZE_MODE_DELAYED = _mod.FREEZE_MODE_DELAYED
FREEZE_MODE_INTERMITTENT = _mod.FREEZE_MODE_INTERMITTENT
FREEZE_MODE_UNKNOWN = _mod.FREEZE_MODE_UNKNOWN


def _window(
    *,
    wall_s: float = 600.0,
    advance_s: float = 600.0,
    lag_s: float = 600.0,
    ticks: int = 2370,
    samples: int = 40,
    min_lag_s: float | None = None,
) -> "HeartbeatWindow":
    """Build a window: `wall_s` of heartbeats whose clock moved `advance_s`.

    `min_lag_s` defaults to `lag_s` — a clock that stayed a constant distance
    behind, which is the delayed-feed shape.
    """
    last_recv = NOW
    first_recv = NOW - timedelta(seconds=wall_s)
    last_tick = last_recv - timedelta(seconds=lag_s)
    return HeartbeatWindow(
        first_received_utc=first_recv,
        last_received_utc=last_recv,
        first_last_tick_utc=last_tick - timedelta(seconds=advance_s),
        last_last_tick_utc=last_tick,
        tick_count=ticks,
        samples=samples,
        min_lag_s=lag_s if min_lag_s is None else min_lag_s,
    )


def test_mode_delayed_matches_the_2026_07_23_all_fleet_event():
    # NT restarted 2026-07-23 12:11:30Z and logged "Instrument with delayed data
    # has been detected" for 24 instruments at 12:13:19Z. Every root's clock then
    # sat 600s ± 2s behind for two sessions while ticks kept flowing (ES: 92,428
    # ticks over 390 RTH minutes = 237/min). The clock ADVANCES 1:1 — delayed.
    assert classify_stale_mode(_window()) == FREEZE_MODE_DELAYED


def test_mode_delayed_holds_for_the_thinnest_delayed_instrument():
    # PL OCT26 was the thinnest instrument on the delayed feed: 4,830 ticks over
    # 390 RTH minutes = 12.4/min, still an order of magnitude above the floor.
    assert classify_stale_mode(_window(ticks=124)) == FREEZE_MODE_DELAYED


def test_mode_frozen_when_the_clock_does_not_move_at_all():
    # The weekend / dead-feed shape: rows keep arriving, the clock never moves.
    assert (
        classify_stale_mode(_window(advance_s=0.0, ticks=0, lag_s=68_760.0))
        == FREEZE_MODE_FROZEN
    )


def test_mode_frozen_for_a_delivery_period_contract_that_barely_prints():
    # GC AUG26 on 2026-08-04, inside its delivery period: 30 prints across 390
    # RTH minutes = 0.077/min. A sparse contract can fake a high advance ratio
    # (two prints far apart), so the tick-rate floor is what keeps this FROZEN —
    # this is the shape the issue misread as a gold feed/entitlement fault.
    assert (
        classify_stale_mode(_window(advance_s=560.0, ticks=1, lag_s=14_557.0))
        == FREEZE_MODE_FROZEN
    )


def test_mode_frozen_when_the_clock_jumps_far_past_wall_time():
    # A single late print in an otherwise dead contract overshoots the ratio
    # band (GC AUG26 showed a 20x day-level ratio on 2026-08-10). Not delayed.
    assert (
        classify_stale_mode(_window(advance_s=12_000.0, ticks=36))
        == FREEZE_MODE_FROZEN
    )


@pytest.mark.parametrize(
    "window",
    [
        None,
        _window(samples=3),                      # too few samples to judge
        _window(wall_s=0.0),                     # no elapsed wall time
        HeartbeatWindow(None, None, None, None, 0, 40, 600.0),  # missing timestamps
    ],
)
def test_mode_unknown_is_the_fail_safe_for_an_unjudgeable_window(window):
    assert classify_stale_mode(window) == FREEZE_MODE_UNKNOWN


def test_mode_defaults_to_unknown_and_never_changes_which_findings_fire():
    # Classification is DIAGNOSTIC: passing no windows must yield exactly the
    # same findings, with mode UNKNOWN. A label must never gate.
    kwargs = dict(
        now_utc=NOW,
        ibkr_last_bar_utc={"GC.v.0": _ago(5)},
        nt_last_tick_utc={"GC 08-26": _ago(300)},
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
    )
    without = detect_stale_ticks(**kwargs)
    with_windows = detect_stale_ticks(
        **kwargs, nt_heartbeat_windows={"GC 08-26": _window()}
    )
    assert [f.root for f in without] == [f.root for f in with_windows] == ["GC"]
    assert without[0].mode == FREEZE_MODE_UNKNOWN
    assert with_windows[0].mode == FREEZE_MODE_DELAYED


def test_mode_window_is_matched_per_contract_not_per_root():
    # The exporter never unsubscribes a rolled-off contract, so GC AUG26 kept
    # publishing a 17-hour-stale clock alongside a healthy GC DEC26 well after
    # the 2026-08-06 roll. The window must follow the SAME key the age came
    # from, or a finding gets labelled by a contract it does not describe.
    findings = detect_stale_ticks(
        now_utc=NOW,
        ibkr_last_bar_utc={"GC.v.0|GC 08-26": _ago(5)},
        nt_last_tick_utc={"GC 08-26": _ago(14_557), "GC 12-26": _ago(2)},
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
        instrument_nt_contracts={"GC.v.0|GC 08-26": "GC 08-26"},
        nt_heartbeat_windows={
            "GC 08-26": _window(advance_s=560.0, ticks=1, lag_s=14_557.0),
            "GC 12-26": _window(advance_s=600.0, ticks=90_000, lag_s=2.0),
        },
    )
    assert len(findings) == 1
    assert findings[0].nt_contract == "GC 08-26"
    assert findings[0].mode == FREEZE_MODE_FROZEN


def test_finding_carries_matching_heartbeat_source_without_changing_detection():
    """#1977: the alert names the source already carried by the heartbeat.

    Provenance is diagnostic only. Adding it must not suppress, create, or
    redirect a finding, including when multiple contracts share a root.
    """
    stale_window = replace(
        _window(advance_s=0.0, ticks=0, lag_s=420.0),
        source="nt_marketdata",
        provider="IBKR",
    )
    findings = detect_stale_ticks(
        now_utc=NOW,
        ibkr_last_bar_utc={"QM.v.0|QM 10-26": _ago(5)},
        nt_last_tick_utc={"QM OCT26": _ago(420), "QM DEC26": _ago(2)},
        nt_stale_threshold_s=NT_THRESH,
        ibkr_fresh_max_age_s=IBKR_FRESH,
        instrument_nt_contracts={"QM.v.0|QM 10-26": "QM OCT26"},
        nt_heartbeat_windows={
            "QM OCT26": stale_window,
            "QM DEC26": replace(_window(lag_s=2.0), provider="Rithmic"),
        },
    )

    assert len(findings) == 1
    assert findings[0].nt_contract == "QM 10-26"
    assert findings[0].source == "nt_marketdata"
    assert findings[0].provider == "IBKR"


def test_mode_intermittent_for_a_thin_but_live_contract():
    # UB SEP26, 2026-07-22 13:40Z: 2,676 prints in the 10-minute window (268/min)
    # and the clock advancing 1:1, but one gap between prints touched 60.1s. The
    # feed is live and CURRENT — it returns to ~1s behind on the next print. This
    # is a liquidity property of the contract, not a feed fault, and it is the
    # shape that makes a flat 60s threshold expensive fleet-wide.
    assert (
        classify_stale_mode(_window(lag_s=60.1, ticks=2676, min_lag_s=0.4))
        == FREEZE_MODE_INTERMITTENT
    )


def test_mode_delayed_requires_the_clock_to_never_catch_up():
    # Same advancing clock and healthy tick rate as the intermittent case; only
    # the recovery differs. NT's delayed feed never got within 598s of real time
    # across two whole sessions — that persistence is what makes it DELAYED.
    assert classify_stale_mode(_window(min_lag_s=598.0)) == FREEZE_MODE_DELAYED
    assert classify_stale_mode(_window(min_lag_s=0.4)) == FREEZE_MODE_INTERMITTENT


def test_mode_unknown_when_an_advancing_clock_has_no_recovery_evidence():
    # A live clock with no min_lag_s cannot be split into delayed vs intermittent.
    # Fail to UNKNOWN rather than guess DELAYED: calling a healthy thin contract a
    # feed outage is exactly the misdiagnosis this mode exists to prevent.
    live_but_unmeasured = _window()
    assert (
        classify_stale_mode(replace(live_but_unmeasured, min_lag_s=None))
        == FREEZE_MODE_UNKNOWN
    )


def test_mode_delayed_boundary_follows_the_configured_threshold():
    # The recovery test is measured against the SAME threshold that made the
    # finding fire, so raising the threshold cannot leave a mode that contradicts it.
    assert (
        classify_stale_mode(_window(min_lag_s=90.0), stale_threshold_s=60.0)
        == FREEZE_MODE_DELAYED
    )
    assert (
        classify_stale_mode(_window(min_lag_s=90.0), stale_threshold_s=120.0)
        == FREEZE_MODE_INTERMITTENT
    )
