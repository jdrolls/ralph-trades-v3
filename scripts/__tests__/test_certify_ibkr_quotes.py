"""Hermetic focused tests for the #1592 quote certification command."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "certify_ibkr_quotes.py"
_spec = importlib.util.spec_from_file_location("_t1592_certify", _PATH)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["_t1592_certify"] = _mod
_spec.loader.exec_module(_mod)

NOW = datetime(2026, 8, 14, 15, 0, tzinfo=timezone.utc)


class Row:
    def __init__(self, **fields):
        self._mapping = fields


class Query:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class FakeDb:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((str(sql), params))
        return Query(self.rows)


def _seat(seat_id=1, root="ES", tick=0.25):
    return _mod.EnabledSeat(seat_id, f"{root}.v.0", root, tick)


def _sample(contract="ES 09-26", *, received=NOW, age=1, bid=5000.0, ask=5000.25,
            provider="IBKR", snapshot_ok=True, quote_count=10):
    stamp = received - timedelta(seconds=age)
    return _mod.QuoteSample(contract, provider, received, bid, ask, stamp, stamp, quote_count, snapshot_ok)


def _quote(bid=5000.0, ask=5000.25, timestamp=NOW):
    return _mod.IBKRQuote(bid, ask, timestamp)


def _history(contract="ES 09-26", *, lag=1, root="ES"):
    return [_sample(contract, received=NOW - timedelta(seconds=(3 - i) * 15), age=lag,
                    bid=5000.0, ask=5000.25, quote_count=10)
            for i in range(4)]


def test_dynamic_enabled_seat_query_includes_live_and_bench_and_returns_ids_roots_ticks():
    db = FakeDb([
        Row(live_strategy_id=11, instrument_id="ES.v.0", root="ES.v.0", tick_size=0.25),
        Row(live_strategy_id=22, instrument_id="MGC.v.0", root="MGC.v.0", tick_size=0.1),
    ])
    seats = _mod.load_enabled_seats(db)
    assert [(s.live_strategy_id, s.instrument_id, s.root, s.tick_size) for s in seats] == [
        (11, "ES.v.0", "ES", 0.25), (22, "MGC.v.0", "MGC", 0.1),
    ]
    sql = db.calls[0][0]
    assert "i.symbol AS instrument_id" in sql
    assert "i.symbol AS root" in sql
    assert "i.tick_size" in sql
    assert "live_strategies" in sql and "JOIN winners" in sql and "JOIN instruments" in sql
    assert "ls.is_enabled = TRUE" in sql
    assert "bench" not in sql.lower()  # no role filter can omit enabled bench seats


def test_enabled_seat_rejects_malformed_explicit_root():
    db = FakeDb([Row(live_strategy_id=1, instrument_id="ES.v.0", root="ES BAD", tick_size=0.25)])
    with pytest.raises(RuntimeError, match="invalid instrument_id or root"):
        _mod.load_enabled_seats(db)


def test_enabled_seat_rejects_blank_instrument_id():
    db = FakeDb([Row(live_strategy_id=1, instrument_id="  ", root="ES.v.0", tick_size=0.25)])
    with pytest.raises(RuntimeError, match="invalid id, instrument_id, root, or tick_size"):
        _mod.load_enabled_seats(db)


def test_exact_production_resolver_is_used_and_unsupported_root_fails_closed(monkeypatch):
    seen = []
    seat = _seat(root="UNKNOWN")
    results = _mod.certify_seats(
        seats=[seat], resolver=lambda instrument: seen.append(instrument) or "UNKNOWN 09-26",
        quote_samples=[], ibkr_quotes={}, now_utc=NOW,
    )
    assert seen == ["UNKNOWN.v.0"]
    assert results[0].status == "fail"
    assert "unsupported_root" in results[0].evidence["failure_reasons"]


def test_fail_evidence_preserves_the_full_certification_schema():
    result = _mod.certify_contract(
        contract="UNKNOWN 09-26", root="UNKNOWN", tick_size=0.25,
        samples=[], ibkr_quote=None, now_utc=NOW,
    )
    assert result.status == "fail"
    assert {
        "freshness_classification", "feed_parity_verdict", "market_quality_classification",
        "temporal_skew_seconds", "temporal_skew_basis", "nt", "ibkr", "parity_ticks",
        "spread_ticks", "basis_ticks",
    } <= result.evidence.keys()
    assert result.evidence["freshness_classification"] == "unknown"
    assert result.evidence["feed_parity_verdict"] is False


def test_load_quote_samples_skips_malformed_rows_and_returns_valid_samples(monkeypatch):
    monkeypatch.setattr(_mod, "_canonical_contract", lambda instrument: instrument)
    db = FakeDb([
        Row(instrument="ES 09-26", provider="IBKR", received_at=NOW - timedelta(seconds=2), raw_json="not-json"),
        Row(instrument="ES 09-26", provider="IBKR", received_at=NOW - timedelta(seconds=1), raw_json={
            "bid": 5000.0, "ask": 5000.25, "bid_utc": NOW.isoformat(), "ask_utc": NOW.isoformat(),
            "quote_count": 10, "quote_snapshot_ok": True,
        }),
        Row(instrument="NQ 09-26", provider="IBKR", received_at=NOW, raw_json={
            "bid": 20000.0, "ask": 20000.25, "bid_utc": NOW.isoformat(), "ask_utc": NOW.isoformat(),
            "quote_count": 11, "quote_snapshot_ok": True,
        }),
    ])

    samples = _mod.load_quote_samples(db, now_utc=NOW)

    assert [(sample.contract, sample.bid, sample.ask, sample.quote_count) for sample in samples] == [
        ("ES 09-26", 5000.0, 5000.25, 10),
        ("NQ 09-26", 20000.0, 20000.25, 11),
    ]


def test_liquid_contract_enforces_five_second_quote_age():
    result = _mod.certify_contract(
        contract="ES 09-26", root="ES", tick_size=0.25,
        samples=_history(lag=6), ibkr_quote=_quote(), now_utc=NOW,
    )
    assert result.status == "fail"
    assert "nt_quote_age_exceeds_policy" in result.evidence["failure_reasons"]


def test_liquid_quote_fresh_at_nt_capture_passes_after_slow_ibkr_observation():
    ibkr_observed = NOW + timedelta(seconds=6)
    result = _mod.certify_contract(
        contract="ES 09-26", root="ES", tick_size=0.25,
        samples=_history(lag=1),
        ibkr_quote=_mod.IBKRQuote(5000.0, 5000.25, ibkr_observed, ibkr_observed),
        now_utc=ibkr_observed, nt_capture_utc=NOW,
    )
    assert result.status == "pass"
    assert result.evidence["freshness_classification"] == "fresh"
    assert result.evidence["nt"]["quote_age_seconds"] == 1.0
    assert result.evidence["temporal_skew_seconds"] == 7.0
    assert result.evidence["temporal_skew_basis"] == "exchange_event_timestamps"


def test_missing_nt_snapshot_does_not_add_unavailable_quote_age_reason():
    result = _mod.certify_contract(
        contract="ES 09-26", root="ES", tick_size=0.25,
        samples=[], ibkr_quote=_quote(), now_utc=NOW,
    )
    assert result.status == "fail"
    assert {"insufficient_recent_samples", "missing_nt_quote_snapshot"} <= set(result.evidence["failure_reasons"])
    assert "nt_quote_age_exceeds_policy" not in result.evidence["failure_reasons"]


def test_missing_nt_quote_timestamps_fail_closed_for_liquid_contract():
    samples = [
        _mod.QuoteSample(
            "ES 09-26", "IBKR", NOW - timedelta(seconds=(3 - i) * 15),
            5000.0, 5000.25, None, None, 10, True,
        )
        for i in range(4)
    ]
    result = _mod.certify_contract(
        contract="ES 09-26", root="ES", tick_size=0.25,
        samples=samples, ibkr_quote=_quote(), now_utc=NOW,
    )
    assert result.status == "fail"
    assert result.evidence["freshness_classification"] == "stale"
    assert "nt_fixed_delay_unproven" in result.evidence["failure_reasons"]


def test_thin_unknown_quote_clock_is_not_snapshot_confirmed():
    old_quote = NOW - timedelta(seconds=61)
    samples = [
        _mod.QuoteSample(
            "UB 09-26", "IBKR", NOW - timedelta(seconds=(3 - i) * 15),
            120.0, 120.03125,
            old_quote if i < 3 else None,
            old_quote if i < 3 else None,
            10, True,
        )
        for i in range(4)
    ]
    result = _mod.certify_contract(
        contract="UB 09-26", root="UB", tick_size=0.03125,
        samples=samples,
        ibkr_quote=_mod.IBKRQuote(120.0, 120.03125, NOW, NOW),
        now_utc=NOW, nt_capture_utc=NOW,
    )
    assert result.status == "fail"
    assert result.evidence["fixed_delay_classification"] == "unknown"
    assert result.evidence["freshness_classification"] == "stale"
    assert "nt_fixed_delay_unproven" in result.evidence["failure_reasons"]


def test_spread_delta_mismatch_fails_even_when_midpoint_and_sides_match():
    result = _mod.certify_contract(
        contract="ES 09-26", root="ES", tick_size=0.25,
        samples=_history(),
        ibkr_quote=_mod.IBKRQuote(4999.375, 5000.875, NOW),
        now_utc=NOW,
    )
    assert result.status == "fail"
    assert result.evidence["feed_parity_verdict"] is False
    assert "spread_parity_exceeds_policy" in result.evidence["failure_reasons"]


def test_fresh_nt_with_unavailable_ibkr_has_distinct_failure_classification():
    result = _mod.certify_contract(
        contract="ES 09-26", root="ES", tick_size=0.25,
        samples=_history(),
        ibkr_quote=_mod.IBKRQuote(None, None, NOW),
        now_utc=NOW,
    )
    assert result.status == "fail"
    assert result.evidence["freshness_classification"] == "fresh_nt_ibkr_unavailable"
    assert "ibkr_bid_ask_invalid" in result.evidence["failure_reasons"]


def test_thin_contract_allows_old_last_when_bid_ask_are_fresh():
    # Last-tick age is intentionally absent from the predicate: a thin NQ
    # contract may have an old Last while a current two-sided quote is valid.
    samples = _history(contract="NQ 09-26", lag=45)
    # Align NT price to the IBKR quote while retaining its 45s quote age.
    samples = [
        _mod.QuoteSample(s.contract, s.provider, s.received_at, 20000.0, 20000.25,
                         s.bid_utc, s.ask_utc, s.quote_count, s.quote_snapshot_ok)
        for s in samples
    ]
    result = _mod.certify_contract(contract="NQ 09-26", root="NQ", tick_size=0.25,
                                   samples=samples, ibkr_quote=_quote(20000.0, 20000.25), now_utc=NOW)
    assert result.status == "pass"
    assert "last_tick" not in " ".join(result.evidence["failure_reasons"])


def test_thin_snapshot_latency_does_not_age_a_fresh_heartbeat():
    old_quote = NOW - timedelta(seconds=61)
    samples = [
        _mod.QuoteSample(
            "UB 09-26", "IBKR", NOW + timedelta(seconds=1 - (3 - i) * 15),
            120.0, 120.03125, old_quote, old_quote, 10, True,
        )
        for i in range(4)
    ]
    result = _mod.certify_contract(
        contract="UB 09-26", root="UB", tick_size=0.03125, samples=samples,
        ibkr_quote=_mod.IBKRQuote(
            120.0, 120.03125, NOW + timedelta(seconds=10), NOW + timedelta(seconds=10)
        ),
        now_utc=NOW + timedelta(seconds=10), nt_capture_utc=NOW + timedelta(seconds=1),
    )
    assert result.status == "pass"
    assert result.evidence["freshness_classification"] == "unchanged_but_snapshot_confirmed"
    assert result.evidence["nt"]["heartbeat_transport_age_seconds"] == 0.0


@pytest.mark.parametrize("bid,ask,reason", [(0.0, 1.0, "nt_bid_ask_invalid"), (2.0, 1.0, "nt_bid_ask_crossed")])
def test_invalid_zero_or_crossed_nt_quote_fails(bid, ask, reason):
    samples = [_sample(bid=bid, ask=ask) for _ in range(4)]
    result = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=0.25,
                                   samples=samples, ibkr_quote=_quote(), now_utc=NOW)
    assert result.status == "fail"
    assert reason in result.evidence["failure_reasons"]


def test_provider_must_be_exact_ibkr():
    samples = [_sample(provider="InteractiveBrokers") for _ in range(4)]
    result = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                                   samples=samples, ibkr_quote=_quote(), now_utc=NOW)
    assert result.status == "fail"
    assert "nt_provider_not_exact_ibkr" in result.evidence["failure_reasons"]
    assert result.evidence["provider"] == "InteractiveBrokers"
    assert result.evidence["nt"]["max_quote_age_seconds"] == 5.0


def test_fixed_600_second_quote_clock_fails_and_insufficient_history_fails_closed():
    delayed = _history(lag=600)
    result = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                                   samples=delayed, ibkr_quote=_quote(), now_utc=NOW)
    assert result.status == "fail"
    assert result.evidence["fixed_delay_classification"] == "delayed"
    assert "nt_fixed_delay_detected" in result.evidence["failure_reasons"]

    insufficient = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                                          samples=delayed[:3], ibkr_quote=_quote(), now_utc=NOW)
    assert insufficient.status == "fail"
    assert "insufficient_recent_samples" in insufficient.evidence["failure_reasons"]
    assert "nt_fixed_delay_unproven" in insufficient.evidence["failure_reasons"]


def test_spread_and_basis_tolerances_are_tick_and_instrument_aware():
    es = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                               samples=_history(), ibkr_quote=_quote(5001.25, 5001.5), now_utc=NOW)
    # Five ES ticks basis exceeds ES's explicit four-tick policy.
    assert "midpoint_basis_exceeds_policy" in es.evidence["failure_reasons"]

    # Same raw 1.25 point basis is only 1.25 MGC ticks; it must not be judged
    # by ES's absolute-price tolerance.
    mgc_samples = [
        _mod.QuoteSample("MGC 12-26", s.provider, s.received_at, 5000.0, 5000.1,
                         s.bid_utc, s.ask_utc, s.quote_count, s.quote_snapshot_ok)
        for s in _history()
    ]
    mgc = _mod.certify_contract(contract="MGC 12-26", root="MGC", tick_size=1.0,
                                samples=mgc_samples, ibkr_quote=_quote(5001.25, 5001.35), now_utc=NOW)
    assert "midpoint_basis_exceeds_policy" not in mgc.evidence["failure_reasons"]


def test_unresolved_contract_is_persistable_fail_not_omitted():
    seat = _seat(9)
    results = _mod.certify_seats(seats=[seat], resolver=lambda _: (_ for _ in ()).throw(ValueError("missing")),
                                 quote_samples=[], ibkr_quotes={}, now_utc=NOW)
    assert len(results) == 1 and results[0].status == "fail"
    db = FakeDb()
    _mod.persist_results(db, results, certified_at=NOW)
    assert len(db.calls) == 1
    assert db.calls[0][1]["status"] == "fail"


def test_shared_contract_verdict_is_duplicated_per_seat_with_only_pass_or_fail():
    seats = [_seat(1), _seat(2)]
    results = _mod.certify_seats(seats=seats, resolver=lambda _: "ES 09-26",
                                 quote_samples=_history(), ibkr_quotes={"ES 09-26": _quote()}, now_utc=NOW)
    assert [(r.live_strategy_id, r.contract, r.status) for r in results] == [
        (1, "ES 09-26", "pass"), (2, "ES 09-26", "pass"),
    ]
    assert all(r.status in {"pass", "fail"} for r in results)


def test_older_healthy_samples_cannot_mask_current_delayed_quote_clock():
    delayed = _history(lag=600)
    result = _mod.certify_contract(
        contract="ES 09-26", root="ES", tick_size=.25,
        samples=_history(lag=1) + delayed, ibkr_quote=_quote(), now_utc=NOW,
    )
    assert result.status == "fail"
    assert result.evidence["fixed_delay_classification"] == "delayed"
    assert "nt_fixed_delay_detected" in result.evidence["failure_reasons"]


def test_poll_for_fresh_liquid_samples_reloads_until_the_current_quote_window_is_fresh():
    rows = [_history(lag=6), _history(lag=1)]
    loaded = []

    def load(_db, *, now_utc):
        loaded.append(now_utc)
        return rows.pop(0)

    async def no_sleep(_seconds):
        return None

    samples = asyncio.run(_mod.poll_for_fresh_liquid_samples(
        object(), ["ES 09-26"], load_samples=load, clock=lambda: NOW,
        sleep=no_sleep, monotonic=lambda: 0,
    ))
    assert len(loaded) == 2
    assert samples[-1].received_at == NOW


def test_ib_contracts_disambiguates_si_without_changing_other_roots(monkeypatch):
    calls = []

    def fake_future(**kwargs):
        calls.append(kwargs)
        return kwargs

    fake_ib_async = types.ModuleType("ib_async")
    fake_ib_async.Future = fake_future
    fake_feed = types.ModuleType("src.tradovate.ibkr_feed")
    fake_feed.INSTRUMENT_MAP = {
        "ES.v.0": ("ES", "CME"),
        "SI.v.0": ("SI", "COMEX"),
    }
    monkeypatch.setitem(sys.modules, "ib_async", fake_ib_async)
    monkeypatch.setitem(sys.modules, "src.tradovate.ibkr_feed", fake_feed)

    contracts = _mod._ib_contracts(["SI 09-26", "ES 09-26"])
    by_symbol = {contract["symbol"]: contract for contract in contracts.values()}

    assert by_symbol["SI"] == {
        "symbol": "SI",
        "exchange": "COMEX",
        "lastTradeDateOrContractMonth": "202609",
        "multiplier": "5000",
        "tradingClass": "SI",
    }
    assert by_symbol["ES"] == {
        "symbol": "ES",
        "exchange": "CME",
        "lastTradeDateOrContractMonth": "202609",
    }
    assert len(calls) == 2


def test_fetch_ibkr_quotes_contains_per_contract_exceptions_and_sets_connect_timeout():
    class Ticker:
        bid = 5000.0
        ask = 5000.25
        time = NOW

    class FakeIb:
        connected = False

        async def connectAsync(self, *_args, **kwargs):
            self.connected = True
            self.connect_kwargs = kwargs

        async def qualifyContractsAsync(self, contract):
            if contract == "GC":
                raise PermissionError("not authorized")
            return [contract]

        async def reqTickersAsync(self, _contract):
            return [Ticker()]

        def isConnected(self):
            return self.connected

        def disconnect(self):
            self.connected = False

    fake = FakeIb()
    quotes = asyncio.run(_mod.fetch_ibkr_quotes(
        ["ES 09-26", "GC 12-26"], client_id=61, now_utc=NOW,
        ib_factory=lambda: fake,
        contract_builder=lambda _: {"ES 09-26": "ES", "GC 12-26": "GC"},
    ))
    assert fake.connect_kwargs["timeout"] == 10
    assert quotes["ES 09-26"].bid == 5000.0
    assert quotes["GC 12-26"] == _mod.IBKRQuote(None, None, None)


def test_empty_enabled_fleet_is_an_operational_failure(monkeypatch):
    @contextmanager
    def fake_db():
        yield object()

    monkeypatch.setattr(_mod, "_get_db", fake_db)
    monkeypatch.setattr(_mod, "load_enabled_seats", lambda _db: [])
    with pytest.raises(RuntimeError, match="no enabled seats"):
        asyncio.run(_mod.run_certification(dry_run=False, client_id=61, now_utc=NOW))


def test_run_certification_uses_one_post_snapshot_timestamp_for_every_persisted_row(monkeypatch):
    persisted = []
    # One clock read seeds the IBKR helper, one marks the NT capture boundary,
    # and the final read is the shared persistence timestamp.
    times = iter([NOW, NOW, NOW + timedelta(seconds=1)])

    @contextmanager
    def fake_db():
        yield object()

    async def fake_fetch(*_args, **kwargs):
        await kwargs["before_snapshots"]()
        return {"ES 09-26": _quote(timestamp=NOW + timedelta(seconds=1))}

    monkeypatch.setattr(_mod, "_get_db", fake_db)
    monkeypatch.setattr(_mod, "load_enabled_seats", lambda _db: [_seat(1), _seat(2)])
    monkeypatch.setattr(_mod, "_production_resolver", lambda _instrument_id: "ES 09-26")
    monkeypatch.setattr(_mod, "poll_for_fresh_liquid_samples", lambda *_args, **_kwargs: _async_value(_history()))
    monkeypatch.setattr(_mod, "fetch_ibkr_quotes", fake_fetch)
    monkeypatch.setattr(_mod, "persist_results", lambda _db, results, *, certified_at: persisted.append((results, certified_at)))

    results = asyncio.run(_mod.run_certification(
        dry_run=False, client_id=61, clock=lambda: next(times)
    ))
    assert all(result.status == "pass" for result in results)
    assert persisted[0][1] == NOW + timedelta(seconds=1)
    assert len(persisted[0][0]) == 2


async def _async_value(value):
    return value


def test_qualification_latency_does_not_age_a_fresh_liquid_evidence_window():
    current = [NOW]
    captured = []

    class Ticker:
        bid = 5000.0
        ask = 5000.25
        time = NOW + timedelta(seconds=7)

    class FakeIb:
        connected = False

        async def connectAsync(self, *_args, **_kwargs):
            self.connected = True

        async def qualifyContractsAsync(self, contract):
            current[0] += timedelta(seconds=7)
            return [contract]

        async def reqTickersAsync(self, _contract):
            return [Ticker()]

        def isConnected(self):
            return self.connected

        def disconnect(self):
            self.connected = False

    async def capture():
        captured.extend([
            _mod.QuoteSample(s.contract, s.provider, s.received_at + timedelta(seconds=7), s.bid, s.ask,
                             s.bid_utc + timedelta(seconds=7), s.ask_utc + timedelta(seconds=7),
                             s.quote_count, s.quote_snapshot_ok)
            for s in _history()
        ])

    quotes = asyncio.run(_mod.fetch_ibkr_quotes(
        ["ES 09-26"], client_id=61, now_utc=NOW, ib_factory=FakeIb,
        contract_builder=lambda _: {"ES 09-26": "ES"}, before_snapshots=capture,
        clock=lambda: current[0],
    ))
    result = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                                   samples=captured, ibkr_quote=quotes["ES 09-26"],
                                   now_utc=current[0])
    assert result.status == "pass"
    assert quotes["ES 09-26"].observed_at == NOW + timedelta(seconds=7)


def test_slow_contract_does_not_age_other_contract_evidence():
    first = _mod.IBKRQuote(5000.0, 5000.25, NOW, NOW)
    second_time = NOW + timedelta(seconds=20)
    second = _mod.IBKRQuote(5000.0, 5000.25, second_time, second_time)
    first_result = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                                         samples=_history(), ibkr_quote=first,
                                         now_utc=second_time, nt_capture_utc=NOW)
    second_samples = [
        _mod.QuoteSample(s.contract, s.provider, s.received_at + timedelta(seconds=20), s.bid, s.ask,
                         s.bid_utc + timedelta(seconds=20), s.ask_utc + timedelta(seconds=20),
                         s.quote_count, s.quote_snapshot_ok)
        for s in _history()
    ]
    second_result = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                                          samples=second_samples, ibkr_quote=second,
                                          now_utc=second_time)
    assert first_result.status == second_result.status == "pass"
    assert first_result.evidence["nt"]["quote_age_seconds"] == 1.0


def test_wide_matching_gc_is_market_quality_evidence_not_parity_failure():
    samples = [
        _mod.QuoteSample("GC 12-26", s.provider, s.received_at, 2400.0, 2400.5,
                         s.bid_utc, s.ask_utc, s.quote_count, s.quote_snapshot_ok)
        for s in _history()
    ]
    result = _mod.certify_contract(contract="GC 12-26", root="GC", tick_size=.1,
                                   samples=samples, ibkr_quote=_quote(2400.0, 2400.5), now_utc=NOW)
    assert result.status == "pass"
    assert result.evidence["feed_parity_verdict"] is True
    assert result.evidence["market_quality_classification"] == "wide"


def test_narrow_bid_ask_mismatch_fails_feed_parity():
    result = _mod.certify_contract(contract="ES 09-26", root="ES", tick_size=.25,
                                   samples=_history(), ibkr_quote=_quote(5001.5, 5001.75), now_utc=NOW)
    assert result.status == "fail"
    assert result.evidence["feed_parity_verdict"] is False
    assert {"bid_parity_exceeds_policy", "ask_parity_exceeds_policy"} <= set(result.evidence["failure_reasons"])


def test_thin_unchanged_quote_is_confirmed_by_current_matching_snapshot():
    old_quote_time = NOW - timedelta(seconds=61)
    samples = [
        _mod.QuoteSample("UB 09-26", "IBKR", NOW - timedelta(seconds=(3 - i) * 15),
                         120.0, 120.03125, old_quote_time, old_quote_time, 10, True)
        for i in range(4)
    ]
    result = _mod.certify_contract(contract="UB 09-26", root="UB", tick_size=.03125,
                                   samples=samples, ibkr_quote=_quote(120.0, 120.03125), now_utc=NOW)
    assert result.status == "pass"
    assert result.evidence["freshness_classification"] == "unchanged_but_snapshot_confirmed"


@pytest.mark.parametrize("received,ibkr_bid,reason", [
    (NOW - timedelta(seconds=6), 120.0, "nt_heartbeat_transport_stale"),
    (NOW, 120.5, "bid_parity_exceeds_policy"),
])
def test_thin_unchanged_quote_fails_without_current_matching_transport(received, ibkr_bid, reason):
    old_quote_time = NOW - timedelta(seconds=61)
    samples = [
        _mod.QuoteSample("UB 09-26", "IBKR", received - timedelta(seconds=(3 - i) * 15),
                         120.0, 120.03125, old_quote_time, old_quote_time, 10, True)
        for i in range(4)
    ]
    result = _mod.certify_contract(contract="UB 09-26", root="UB", tick_size=.03125,
                                   samples=samples, ibkr_quote=_quote(ibkr_bid, ibkr_bid + .03125), now_utc=NOW)
    assert result.status == "fail"
    assert reason in result.evidence["failure_reasons"]
    assert result.evidence["freshness_classification"] == "stale"


def test_dry_run_does_not_write(monkeypatch):
    writes = []

    @contextmanager
    def fake_db():
        yield object()

    async def fake_quotes(*_args, **kwargs):
        await kwargs["before_snapshots"]()
        return {"ES 09-26": _quote()}

    monkeypatch.setattr(_mod, "_get_db", fake_db)
    monkeypatch.setattr(_mod, "load_enabled_seats", lambda db: [_seat()])
    monkeypatch.setattr(_mod, "load_quote_samples", lambda db, now_utc: _history())
    monkeypatch.setattr(_mod, "_production_resolver", lambda _: "ES 09-26")
    monkeypatch.setattr(_mod, "fetch_ibkr_quotes", fake_quotes)
    monkeypatch.setattr(_mod, "persist_results", lambda *args, **kwargs: writes.append(args))
    results = asyncio.run(_mod.run_certification(dry_run=True, client_id=61, now_utc=NOW))
    assert results[0].status == "pass"
    assert writes == []
