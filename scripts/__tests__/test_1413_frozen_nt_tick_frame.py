"""#1413 — frozen NT tick frames are detected without a broker mirror or DB."""
from datetime import datetime, timedelta
import os
import sys

import pytest

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)

from single_frame_price_sanity import (  # noqa: E402
    assess_frozen_tick_frames,
    build_frozen_tick_findings,
)

_ACCOUNT = "SimCT-Tradeify-2"
_CONTRACT = "GC AUG26"
_FROZEN_AT = datetime(2026, 7, 31, 17, 30, 50, 447000)
_FILL_TIMES = [
    datetime(2026, 7, 31, 18, 2, 24, 759000),
    datetime(2026, 7, 31, 18, 13, 33, 378000),
    datetime(2026, 7, 31, 18, 15, 38, 935000),
    datetime(2026, 7, 31, 19, 45, 39, 63000),
    datetime(2026, 7, 31, 19, 45, 46, 214000),
    datetime(2026, 7, 31, 20, 1, 27, 458000),
]
_PRICES = [4050.7, 4050.6, 4050.6, 4046.8, 4046.8, 4049.5]


def _fills(contract=_CONTRACT, times=_FILL_TIMES):
    return [
        {
            "account": _ACCOUNT,
            "instrument": contract,
            "price": price,
            "nt_time": nt_time,
        }
        for price, nt_time in zip(_PRICES, times)
    ]


def _heartbeats(contract=_CONTRACT, last_tick=_FROZEN_AT):
    received_at = datetime(2026, 7, 31, 17, 55)
    end = datetime(2026, 7, 31, 20, 5)
    rows = []
    while received_at <= end:
        rows.append({
            "instrument": contract,
            "last_tick_utc": last_tick,
            "received_at": received_at,
        })
        received_at += timedelta(seconds=15)
    return rows


def test_production_replay_detects_all_six_frozen_gc_fills():
    assessment = assess_frozen_tick_frames(_fills(), _heartbeats())

    assert len(assessment["cohorts"]) == 1
    cohort = assessment["cohorts"][0]
    assert cohort["frozen_count"] == 6
    assert cohort["status"] == "assessed"
    assert cohort["max_frozen_age_s"] == pytest.approx(9037, abs=2)


def test_live_tick_clock_is_clean():
    heartbeats = _heartbeats()
    for heartbeat in heartbeats:
        heartbeat["last_tick_utc"] = heartbeat["received_at"]

    cohort = assess_frozen_tick_frames(_fills(), heartbeats)["cohorts"][0]

    assert cohort["frozen_count"] == 0
    assert cohort["status"] == "assessed"


def test_exporter_gap_is_unassessed_not_clean():
    heartbeats = [{
        "instrument": _CONTRACT,
        "last_tick_utc": _FROZEN_AT,
        "received_at": datetime(2026, 7, 31, 17, 30),
    }]

    assessment = assess_frozen_tick_frames(_fills(), heartbeats)
    cohort = assessment["cohorts"][0]

    assert cohort["frozen_count"] == 0
    assert cohort["uncovered_count"] == len(_FILL_TIMES)
    assert cohort["status"] == "unassessed"
    assert any(
        finding["kind"] == "G_FROZEN_TICK_UNASSESSED"
        for finding in build_frozen_tick_findings(assessment)
    )


def test_fresh_back_month_does_not_mask_frozen_front_month():
    heartbeats = _heartbeats()
    heartbeats.extend(_heartbeats("GC DEC26", last_tick=datetime(2026, 7, 31, 20, 5)))
    for heartbeat in heartbeats:
        if heartbeat["instrument"] == "GC DEC26":
            heartbeat["last_tick_utc"] = heartbeat["received_at"]

    cohort = assess_frozen_tick_frames(_fills("  gc   aug26 "), heartbeats)["cohorts"][0]

    assert cohort["frozen_count"] == len(_FILL_TIMES)
    assert cohort["status"] == "assessed"


def test_empty_heartbeat_list_is_unassessed_not_clean():
    cohort = assess_frozen_tick_frames(_fills(), [])["cohorts"][0]

    assert cohort["frozen_count"] == 0
    assert cohort["status"] == "unassessed"


def test_frozen_threshold_is_strict():
    fill_time = datetime(2026, 7, 31, 18, 0)
    heartbeat = {
        "instrument": _CONTRACT,
        "received_at": fill_time,
        "last_tick_utc": fill_time - timedelta(seconds=300),
    }
    fills = _fills(times=[fill_time, fill_time + timedelta(microseconds=1)])

    cohort = assess_frozen_tick_frames(fills, [heartbeat])["cohorts"][0]

    assert cohort["assessed_count"] == 2
    assert cohort["frozen_count"] == 1
    assert cohort["frozen_fills"][0]["nt_time"] == fill_time + timedelta(microseconds=1)
    with pytest.raises(ValueError):
        assess_frozen_tick_frames(fills, [heartbeat], stale_threshold_s=-1)
    with pytest.raises(ValueError):
        assess_frozen_tick_frames(fills, [heartbeat], coverage_max_gap_s=float("inf"))


def test_partial_coverage_still_publishes_its_blind_spot():
    """A cohort that assessed SOME fills must not bury the uncovered rest.

    The exporter covers only the first three fills; the last three have no
    heartbeat within the coverage window. Status is "assessed" (three legs were
    genuinely assessed) — but the three uncovered legs are exactly where a
    frozen clock could hide, so a G_FROZEN_TICK_UNASSESSED finding is required.
    """
    heartbeats = [
        heartbeat for heartbeat in _heartbeats()
        if heartbeat["received_at"] <= datetime(2026, 7, 31, 18, 16)
    ]

    assessment = assess_frozen_tick_frames(_fills(), heartbeats)
    cohort = assessment["cohorts"][0]

    assert cohort["status"] == "assessed"
    assert cohort["assessed_count"] == 3
    assert cohort["uncovered_count"] == 3

    unassessed = [
        finding for finding in build_frozen_tick_findings(assessment)
        if finding["kind"] == "G_FROZEN_TICK_UNASSESSED"
    ]
    assert len(unassessed) == 1
    assert unassessed[0]["uncovered_count"] == 3
    assert "partially unassessed" in unassessed[0]["detail"]


def test_frozen_tick_findings_never_leak_category_f():
    frozen = assess_frozen_tick_frames(_fills(), _heartbeats())
    unassessed = assess_frozen_tick_frames(_fills("CL SEP26"), [])
    live_heartbeats = _heartbeats("SI SEP26")
    for heartbeat in live_heartbeats:
        heartbeat["last_tick_utc"] = heartbeat["received_at"]
    clean = assess_frozen_tick_frames(_fills("SI SEP26"), live_heartbeats)

    findings = (
        build_frozen_tick_findings(frozen)
        + build_frozen_tick_findings(unassessed)
        + build_frozen_tick_findings(clean)
    )

    assert findings
    assert not any(finding["kind"].startswith("F_") for finding in findings)


def test_frozen_tick_finding_attributes_source_without_weakening_detection():
    """#1977: audit evidence says which NT feed froze and still stays H-class."""
    heartbeats = [{
        "instrument": "QM OCT26",
        "last_tick_utc": datetime(2026, 9, 18, 13, 45),
        "received_at": datetime(2026, 9, 18, 13, 50),
        "source": "nt_marketdata",
        "provider": "IBKR",
        "quote_snapshot_ok": True,
    }]
    fills = _fills(
        "QM OCT26",
        times=[datetime(2026, 9, 18, 13, 51)],
    )

    assessment = assess_frozen_tick_frames(fills, heartbeats)
    finding = build_frozen_tick_findings(assessment)[0]
    frozen_fill = assessment["cohorts"][0]["frozen_fills"][0]

    assert finding["kind"] == "H_FROZEN_TICK_FRAME"
    assert finding["providers"] == ["IBKR"]
    assert finding["sources"] == ["nt_marketdata"]
    assert "source=nt_marketdata provider=IBKR" in finding["detail"]
    assert frozen_fill["quote_snapshot_ok"] is True
