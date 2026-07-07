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
        ("GC", ""),
        (None, ""),
    ],
)
def test_canonical_nt_contract(raw, expected):
    assert canonical_nt_contract(raw) == expected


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
