"""Hermetic #1661 integration regressions for attested live_bars audit fallback."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "scripts", ROOT / "engine"):
    sys.path.insert(0, str(path))

spec = importlib.util.spec_from_file_location("post_market_audit_1661", ROOT / "scripts" / "post_market_audit.py")
pma = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(pma)

UTC = timezone.utc
TARGET = date(2026, 9, 1)
START = datetime(2026, 9, 1, 13, 30, tzinfo=UTC)
STRATEGY = (1661, "orb", "NQ.v.0", '{"base_timeframe":"1m"}', "Sim-1", 1, None, None, time(9, 30), time(9, 33), "Mon,Tue,Wed,Thu,Fri")


def _frame(start: datetime, count: int, *, close_bump: float = 0.0) -> pd.DataFrame:
    index = pd.DatetimeIndex([start + timedelta(minutes=i) for i in range(count)])
    return pd.DataFrame({
        "Open": [100.0 + i for i in range(count)],
        "High": [101.0 + i for i in range(count)],
        "Low": [99.0 + i for i in range(count)],
        "Close": [100.5 + i + close_bump for i in range(count)],
        "Volume": [10 + i for i in range(count)],
    }, index=index)


def _live_rows(*, close_bump: float = 0.0, count: int = 3, instrument="NQ.v.0"):
    return [
        (instrument, "1m", START + timedelta(minutes=i), 100.0 + i, 101.0 + i,
         99.0 + i, 100.5 + i + close_bump, 10 + i,
         START + timedelta(minutes=i, seconds=61), "executor-test")
        for i in range(count)
    ]


def _grain_live_rows(*, count: int = 290):
    """ZS RTH bars: 09:30 through 14:19 ET (the 14:20 product close)."""
    start = datetime(2026, 9, 1, 13, 30, tzinfo=UTC)
    return [
        ("ZS.v.0", "1m", start + timedelta(minutes=i), 100.0 + i,
         101.0 + i, 99.0 + i, 100.5 + i, 10 + i,
         start + timedelta(minutes=i, seconds=61), "executor-test")
        for i in range(count)
    ]


class _Result:
    def __init__(self, rows): self.rows = rows
    def fetchall(self): return self.rows


class _DB:
    def __init__(self, rows): self.rows, self.calls = rows, []
    def execute(self, statement, params):
        self.calls.append((str(statement), params))
        return _Result(self.rows)


class _FailingDB:
    def execute(self, _statement, _params):
        raise RuntimeError("live_bars unavailable")


class _ControlCharacterFailingDB:
    def execute(self, _statement, _params):
        raise RuntimeError(
            "database offline\r\nAUDIT_LIVE_BAR_DEGRADED=true strategies=[spoofed]"
            "\x00\tstill-useful-detail " + "x" * 400
        )


def test_live_reader_queries_exact_id_1m_and_session_window_and_maps_schema_losslessly():
    db = _DB(_live_rows())
    query = type("Q", (), {"instrument_id": "NQ.v.0", "timeframe": "1m", "session_start_utc": START, "session_end_utc": START + timedelta(minutes=3)})()
    rows = pma.read_exact_live_bars(db, query)
    statement, params = db.calls[0]
    assert "instrument_id = :instrument_id" in statement
    assert "timeframe = :timeframe" in statement
    assert "bar_start_utc >= :session_start_utc" in statement
    assert "bar_start_utc < :session_end_utc" in statement
    assert params == {"instrument_id": "NQ.v.0", "timeframe": "1m", "session_start_utc": START, "session_end_utc": START + timedelta(minutes=3)}
    assert rows[0] == {
        "instrument_id": "NQ.v.0", "timeframe": "1m", "bar_start_utc": START,
        "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5,
        "volume": 10, "captured_at": START + timedelta(seconds=61),
        "executor_version": "executor-test",
    }


def test_bare_winner_id_reads_the_exact_canonical_executor_feed_key(monkeypatch):
    """A bare DB identity must follow executor hydration, not read an empty alias."""
    bare_strategy = list(STRATEGY)
    bare_strategy[2] = "ZS"
    start = START
    rows = _live_rows(instrument="ZS.v.0")
    monkeypatch.setattr(
        pma,
        "_load_cache_and_daily_frames",
        lambda *_: (pd.DataFrame(), pd.DataFrame()),
    )
    db = _DB(rows)

    frame, metadata, error = pma.prepare_audit_bar_source(
        db, tuple(bare_strategy), TARGET, as_of_utc=start + timedelta(hours=1)
    )

    assert error is None
    assert frame is not None
    assert db.calls[0][1]["instrument_id"] == "ZS.v.0"
    assert metadata["instrument_id"] == "ZS"
    assert metadata["live_instrument_id"] == "ZS.v.0"
    assert metadata["live_attestation"]["status"] == "selected"


def test_zs_rth_live_bars_are_attested_through_the_grain_close(monkeypatch):
    """A complete 290-bar ZS session ends at 14:19 ET, one bar before 14:20 close."""
    strategy = list(STRATEGY)
    strategy[2] = "ZS"
    strategy[9] = time(16, 0)
    monkeypatch.setattr(
        pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), pd.DataFrame())
    )
    start = datetime(2026, 9, 1, 13, 30, tzinfo=UTC)
    db = _DB(_grain_live_rows())

    frame, metadata, error = pma.prepare_audit_bar_source(
        db, tuple(strategy), TARGET, as_of_utc=start + timedelta(hours=6)
    )

    assert error is None
    assert metadata["live_attestation"]["status"] == "selected"
    assert metadata["live_attestation"]["capture_provenance"]["bar_count"] == 290
    assert metadata["live_attestation"]["capture_provenance"]["last_bar_start_utc"] == str(
        start + timedelta(minutes=289)
    )
    assert frame is not None and len(frame) == 290
    _statement, query = db.calls[0]
    assert query["session_start_utc"] == start
    assert query["session_end_utc"] == start + timedelta(minutes=290)


def test_zs_missing_rth_minute_remains_unattested(monkeypatch):
    strategy = list(STRATEGY)
    strategy[2] = "ZS"
    strategy[9] = time(16, 0)
    monkeypatch.setattr(
        pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), pd.DataFrame())
    )
    rows = _grain_live_rows()
    del rows[137]

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB(rows), tuple(strategy), TARGET,
        as_of_utc=datetime(2026, 9, 1, 19, 30, tzinfo=UTC),
    )

    assert frame is None
    assert error is not None
    assert metadata["live_attestation"]["reason"] == "noncontiguous_1m_coverage"
    assert metadata["live_bar_source_degraded"] is True


def test_zs_missing_final_rth_minute_is_incomplete_not_complete(monkeypatch):
    strategy = list(STRATEGY)
    strategy[2] = "ZS"
    strategy[9] = time(16, 0)
    monkeypatch.setattr(
        pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), pd.DataFrame())
    )
    rows = _grain_live_rows()
    del rows[-1]  # 289 contiguous bars end at 14:18 ET; 14:19 is missing.
    assert len(rows) == 289

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB(rows), tuple(strategy), TARGET,
        as_of_utc=datetime(2026, 9, 1, 19, 30, tzinfo=UTC),
    )

    assert frame is None
    assert error is not None
    assert metadata["live_attestation"]["reason"] == "session_coverage_incomplete"
    assert metadata["live_attestation"]["capture_provenance"]["bar_count"] == 0
    assert metadata["live_bar_source_degraded"] is True


def test_grain_multi_segment_audit_session_fails_closed():
    from src.live.session import get_session_config

    extended_rth = get_session_config(
        time(9, 30), time(19, 0), instrument="ZS.v.0"
    )
    assert pma._session_bounds_utc(TARGET, extended_rth)[1] == pd.Timestamp(
        datetime(2026, 9, 1, 18, 20, tzinfo=UTC)
    )

    for grain_session in (
        get_session_config(
            time(18, 0), time(17, 0), "Sun,Mon,Tue,Wed,Thu", instrument="ZS.v.0"
        ),
        get_session_config(time(9, 30), time(21, 0), instrument="ZS.v.0"),
    ):
        try:
            pma._session_bounds_utc(TARGET, grain_session)
        except ValueError as exc:
            assert "multiple" in str(exc) or "closed market segments" in str(exc)
        else:
            raise AssertionError("multi-segment grain session was treated as contiguous")


def test_grain_freshness_uses_regular_close_for_daily_cache_sources(monkeypatch):
    complete = _frame(datetime(2026, 9, 1, 13, 30, tzinfo=UTC), 290)
    stale = _frame(datetime(2026, 8, 31, 13, 30, tzinfo=UTC), 280)

    assert pma._check_bar_freshness(complete, TARGET, "ZS.v.0") == ("OK", None)
    stale_status, stale_reason = pma._check_bar_freshness(stale, TARGET, "ZS.v.0")
    assert stale_status == "STALE"
    assert "session close" in stale_reason

    strategy = list(STRATEGY)
    strategy[2] = "ZS.v.0"
    monkeypatch.setattr(pma, "load_combined_data", lambda *_: complete)
    assert pma._is_data_fresh_for_strategy(tuple(strategy), TARGET) == ("fresh", "ok")
    monkeypatch.setattr(pma, "load_combined_data", lambda *_: stale)
    status, reason = pma._is_data_fresh_for_strategy(tuple(strategy), TARGET)
    assert status == "stale"
    assert "session close" in reason


def test_signal_session_receives_grain_instrument_for_executor_parity():
    from src.live.session import get_session_config

    grain = get_session_config(time(9, 30), time(16, 0), instrument="ZS.v.0")
    signal_at_1413_et = datetime(2026, 9, 1, 18, 13, tzinfo=UTC)
    signal_at_1414_et = datetime(2026, 9, 1, 18, 14, tzinfo=UTC)
    assert pma._session_bounds_utc(TARGET, grain)[1] == pd.Timestamp(
        datetime(2026, 9, 1, 18, 20, tzinfo=UTC)
    )
    # Signal timestamps are left-labelled bar starts; a 14:13 bar is known at
    # 14:14 and remains entryable. A 14:14 bar is known at the 14:15 cutoff.
    assert pma._signal_is_live_entryable(signal_at_1413_et, grain, "1m")
    assert not pma._signal_is_live_entryable(signal_at_1414_et, grain, "1m")
    # The executor's actual evaluation-time gate has the exact requested boundary.
    assert grain.can_enter(datetime(2026, 9, 1, 14, 14))
    assert not grain.can_enter(datetime(2026, 9, 1, 14, 15))


def test_20260901_four_parquet_fresh_live_bars_fixture_selects_live_fallback(monkeypatch):
    """Four affected parquet consumers, no daily export: fresh exact live data enables parity."""
    # Historical cache context models the four-parquet incident without creating files.
    cache = _frame(START - timedelta(minutes=60), 60)
    db = _DB(_live_rows())
    monkeypatch.setattr(pma, "_load_cache_and_daily_frames", lambda *_: (cache, pd.DataFrame()))

    frame, metadata, error = pma.prepare_audit_bar_source(
        db, STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert error is None
    assert metadata["selected_source"] == "live_bars_attested_with_cache_context"
    assert metadata["live_attested_fallback"] is True
    assert metadata["live_attestation"]["status"] == "selected"
    assert len(frame) == 63
    assert frame.loc[pd.Timestamp(START), "Close"] == 100.5


def test_daily_and_live_disagreement_is_never_merged_or_selected(monkeypatch):
    db = _DB(_live_rows())
    monkeypatch.setattr(pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), _frame(START, 3, close_bump=1.0)))

    frame, metadata, error = pma.prepare_audit_bar_source(
        db, STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert frame is None
    assert "disagreement" in error
    assert metadata["reconciliation"]["conflicts"][0]["fields"] == ["close"]


def test_reconciliation_receipts_are_bounded_to_target_session(monkeypatch):
    """#1969: historical signal context must not expand target-day receipts."""
    historical = _frame(START - timedelta(days=100), 100_000)
    session = _frame(START, 3)
    cache = pd.concat([historical, session])
    monkeypatch.setattr(
        pma,
        "_load_cache_and_daily_frames",
        lambda *_: (cache, session.copy()),
    )

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB(_live_rows()), STRATEGY, TARGET,
        as_of_utc=START + timedelta(hours=1),
    )

    assert error is None
    assert frame is not None and len(frame) == len(cache)
    assert metadata["reconciliation"]["receipt_count"] == 3
    assert metadata["reconciliation"]["missing_source_receipt_count"] == 0


def test_missing_daily_with_incomplete_or_reader_failed_live_is_explicitly_degraded(monkeypatch):
    monkeypatch.setattr(pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), pd.DataFrame()))

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB(_live_rows(count=2)), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )
    assert frame is None
    assert "unattested" in error
    assert metadata["live_attestation"]["reason"] == "session_coverage_incomplete"
    assert metadata["live_bar_source_degraded"] is True
    assert metadata["live_bar_source_error"] == error

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB([]), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )
    assert frame is None
    assert metadata["live_attestation"]["reason"] == "empty_source"
    assert metadata["live_bar_source_degraded"] is True
    assert metadata["live_bar_source_error"] == error

    frame, metadata, error = pma.prepare_audit_bar_source(
        _FailingDB(), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )
    assert frame is None
    assert "reader failed" in error
    assert metadata["live_bar_source_degraded"] is True
    assert metadata["live_bar_source_error"] == error


def test_reader_errors_are_bounded_and_single_line_in_audit_markers(monkeypatch):
    monkeypatch.setattr(pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), pd.DataFrame()))

    frame, metadata, error = pma.prepare_audit_bar_source(
        _ControlCharacterFailingDB(), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert frame is None
    assert "RuntimeError" in error
    assert len(error) <= pma._READER_ERROR_MAX_CHARS
    assert metadata["live_bar_source_error"] == error
    assert metadata["reader_error"].startswith("reader failure:")
    assert "RuntimeError" in metadata["reader_error"]
    assert len(metadata["live_attestation"]["detail"]) <= pma._READER_ERROR_MAX_CHARS

    marker = pma._format_live_bar_degraded_marker([{
        "id": 1661, "live_bar_source_error": error,
    }])
    provenance = pma._format_raw_bar_source_provenance({
        "id": 1661, "source_metadata": metadata,
    })
    for value in (error, metadata["reader_error"], metadata["live_attestation"]["detail"], marker, provenance):
        assert "\r" not in value and "\n" not in value and "\x00" not in value
    assert marker.startswith("AUDIT_LIVE_BAR_DEGRADED=true strategies=[1661] reason=")
    assert provenance.startswith("  strategy_id=1661 selected=none ")


def test_unsafe_instrument_symbol_cannot_escape_audit_parquet_roots():
    for symbol in ("NQ", "6E", "M2K", "SR3"):
        cache_path, daily_path = pma._audit_parquet_paths(symbol, TARGET)
        assert cache_path.endswith(f"/{symbol}_stitched.parquet")
        assert daily_path.endswith(f"_{symbol}.parquet")

    for unsafe_symbol in ("NQ/../../outside", r"NQ\\..\\outside"):
        try:
            pma._audit_parquet_paths(unsafe_symbol, TARGET)
        except ValueError as exc:
            assert str(exc) == "unsafe instrument symbol for audit parquet path"
        else:  # pragma: no cover - unsafe path construction must fail closed
            raise AssertionError(f"unsafe symbol accepted: {unsafe_symbol!r}")

    unsafe = list(STRATEGY)
    unsafe[2] = "NQ/../../outside.v.0"
    db = _DB([])
    frame, metadata, error = pma.prepare_audit_bar_source(
        db, tuple(unsafe), TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert frame is None
    assert error == "audit live/cache/daily reader failed: ValueError: unsafe instrument symbol for audit parquet path"
    assert metadata["live_bar_source_degraded"] is True
    assert metadata["live_bar_source_error"] == error
    assert db.calls == []


def test_unattested_live_bar_source_survives_unknown_discarded_category_override(monkeypatch):
    """#1661: the outer PARTIAL marker cannot depend on the final category."""
    monkeypatch.setattr(pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), pd.DataFrame()))
    _frame_value, metadata, source_error = pma.prepare_audit_bar_source(
        _DB(_live_rows(count=2)), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )
    assert source_error is not None
    outcome_kind, _outcome_detail = pma.classify_order_outcome_evidence(
        1661, {}, ["Discarded"]
    )
    assert outcome_kind == "attempted_confirmed_no_fill"

    # This mirrors main(): terminal evidence selects the final category, while
    # raw-source provenance remains attached to the same strategy record.
    categories = {
        "G_EXECUTION_OUTCOME_DEGRADED": [{
            "id": 1661,
            "source_metadata": metadata,
            "live_bar_source_degraded": metadata["live_bar_source_degraded"],
            "live_bar_source_error": metadata["live_bar_source_error"],
        }]
    }
    degraded = pma.collect_live_bar_source_degradation(categories)
    assert [item["id"] for item in degraded] == [1661]
    assert degraded[0]["live_bar_source_error"] == source_error


def test_daily_present_keeps_legacy_source_when_live_is_unattested(monkeypatch):
    """An unavailable optional live source cannot discard an available daily export."""
    monkeypatch.setattr(
        pma,
        "_load_cache_and_daily_frames",
        lambda *_: (pd.DataFrame(), _frame(START, 3)),
    )

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB([]), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert error is None
    assert frame is not None
    assert metadata["selected_source"] == "cache_daily_preferred"
    assert metadata["live_attestation"]["reason"] == "empty_source"
    assert metadata["reconciliation"]["missing_source_receipt_count"] == 3
    assert metadata["live_bar_source_degraded"] is True
    assert "unattested" in metadata["live_bar_source_error"]


def test_off_session_daily_rows_do_not_count_as_target_session_evidence(monkeypatch):
    off_session = _frame(START - timedelta(days=1), 3)
    monkeypatch.setattr(
        pma,
        "_load_cache_and_daily_frames",
        lambda *_: (pd.DataFrame(), off_session),
    )

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB([]), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert frame is None
    assert "daily parquet absent" in error
    assert metadata["selected_source"] is None
    assert metadata["live_bar_source_degraded"] is True


def test_daily_present_reader_failure_blocks_selection_when_live_proof_is_impossible(monkeypatch):
    monkeypatch.setattr(
        pma,
        "_load_cache_and_daily_frames",
        lambda *_: (pd.DataFrame(), _frame(START, 3)),
    )

    frame, metadata, error = pma.prepare_audit_bar_source(
        _FailingDB(), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert frame is None
    assert "reader failed" in error
    assert metadata["live_attestation"]["reason"] == "reader_failed"
    assert metadata["live_bar_source_degraded"] is True


def test_daily_live_conflict_is_collected_for_partial_verdict(monkeypatch):
    monkeypatch.setattr(
        pma,
        "_load_cache_and_daily_frames",
        lambda *_: (pd.DataFrame(), _frame(START, 3, close_bump=1.0)),
    )

    frame, metadata, error = pma.prepare_audit_bar_source(
        _DB(_live_rows()), STRATEGY, TARGET, as_of_utc=START + timedelta(hours=1)
    )

    assert frame is None
    assert "disagreement" in error
    assert metadata["live_bar_source_degraded"] is True
    categories = {"G_DATA_QUALITY": [{"id": 1661, **metadata}]}
    assert [item["id"] for item in pma.collect_live_bar_source_degradation(categories)] == [1661]


def test_live_attested_fallback_predicate_only_accepts_literal_attestation():
    cases = (
        ({"live_attested_fallback": True}, True),
        (None, False),  # source metadata absent
        ({}, False),  # source metadata empty
        ({"live_attested_fallback": False}, False),
        ({"live_attested_fallback": "true"}, False),  # malformed value
        (["live_attested_fallback"], False),  # malformed metadata boundary
    )

    for metadata, expected in cases:
        assert pma.has_live_attested_fallback(metadata) is expected


def test_live_fallback_skips_legacy_downgrades_only_when_attested():
    cases = (
        ({"live_attested_fallback": True}, "F_BUG_PHANTOM_TRADES"),
        (None, "G_DATA_QUALITY_DEGRADED"),
        ({}, "G_DATA_QUALITY_DEGRADED"),
        ({"live_attested_fallback": False}, "G_DATA_QUALITY_DEGRADED"),
        ({"live_attested_fallback": "true"}, "G_DATA_QUALITY_DEGRADED"),
    )

    for metadata, expected_category in cases:
        stale_category = missing_daily_category = "F_BUG_PHANTOM_TRADES"
        if not pma.has_live_attested_fallback(metadata):
            stale_category, _ = pma.downgrade_signal_divergence_on_stale_bars(
                stale_category, "x", STRATEGY, TARGET,
                freshness_fn=lambda *_: ("stale", "stale"),
            )
            missing_daily_category, _ = pma.downgrade_signal_divergence_on_missing_daily_bar(
                missing_daily_category, "x", STRATEGY, TARGET,
                presence_fn=lambda *_: (False, "missing"),
            )
        assert stale_category == expected_category
        assert missing_daily_category == expected_category


def test_unattested_live_provenance_downgrades_only_bar_derived_finding():
    metadata = {
        "selected_source": "cache_daily_preferred",
        "live_bar_source_degraded": True,
        "live_bar_source_error": (
            "exact live source unattested: capture_before_bar_completed"
        ),
    }

    category, explanation = pma.downgrade_signal_divergence_on_live_bar_degradation(
        "F_BUG_PHANTOM_TRADES", "1 live trades with 0 BT signals", metadata
    )
    assert category == "G_DATA_QUALITY_DEGRADED"
    assert "[LIVE BAR SOURCE DEGRADED] F_BUG_PHANTOM_TRADES" in explanation
    assert "capture_before_bar_completed" in explanation

    # Exact bars are irrelevant to a copy-fill P&L comparison; do not mask it.
    copy_category, copy_explanation = (
        pma.downgrade_signal_divergence_on_live_bar_degradation(
            "F_COPY_TRADE_PNL_DIVERGENCE", "copy mismatch", metadata
        )
    )
    assert (copy_category, copy_explanation) == (
        "F_COPY_TRADE_PNL_DIVERGENCE", "copy mismatch"
    )


def test_attested_or_malformed_live_metadata_cannot_suppress_real_finding():
    for metadata in (
        {"live_attested_fallback": True},
        {},
        None,
        {"live_bar_source_degraded": "true"},
    ):
        category, explanation = (
            pma.downgrade_signal_divergence_on_live_bar_degradation(
                "F_BUG_PHANTOM_TRADES", "real mismatch", metadata
            )
        )
        assert (category, explanation) == (
            "F_BUG_PHANTOM_TRADES", "real mismatch"
        )


def test_1987_bench_phantom_with_unattested_bars_cannot_reach_category_f():
    metadata = {
        "live_bar_source_degraded": True,
        "live_bar_source_error": "capture_before_bar_completed",
    }
    category, explanation = pma.downgrade_signal_divergence_on_live_bar_degradation(
        "F_BUG_PHANTOM_TRADES", "1 live trades with 0 BT signals", metadata
    )
    categories = {
        category: [{
            "id": 1291,
            "type": "donchian",
            "instr": "MES.v.0",
            "explanation": explanation,
            "source_metadata": metadata,
        }]
    }

    bench_observations = pma.extract_bench_fidelity_observations(
        categories, {1291}
    )

    assert bench_observations == []  # already withheld as degraded evidence
    assert categories.get("F_BUG_PHANTOM_TRADES", []) == []
    assert [row["id"] for row in categories["G_DATA_QUALITY_DEGRADED"]] == [1291]
    assert pma.summarize_category_rollup(categories) == {
        "acceptable_variance": 0,
        "findings": 0,
        "needs_review": 1,
    }


def test_custom_session_bounds_are_used_without_fixed_close_assumption(monkeypatch):
    custom = list(STRATEGY)
    custom[8], custom[9] = time(18, 0), time(18, 3)
    start = datetime(2026, 9, 1, 22, 0, tzinfo=UTC)
    rows = [
        ("NQ.v.0", "1m", start + timedelta(minutes=i), 1, 2, 0, 1.5, 1,
         start + timedelta(minutes=i, seconds=61), "executor-test") for i in range(3)
    ]
    monkeypatch.setattr(pma, "_load_cache_and_daily_frames", lambda *_: (pd.DataFrame(), pd.DataFrame()))
    db = _DB(rows)
    frame, metadata, error = pma.prepare_audit_bar_source(db, tuple(custom), TARGET, as_of_utc=start + timedelta(hours=1))
    assert error is None and frame is not None
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert all(isinstance(timestamp, pd.Timestamp) for timestamp in frame.index)
    assert db.calls[0][1]["session_start_utc"] == start
    assert metadata["selected_source"] == "live_bars_attested_with_cache_context"
