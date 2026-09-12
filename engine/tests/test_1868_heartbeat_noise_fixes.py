"""Regression coverage for follower-heartbeat alert noise fixes (#1868)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


_MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "overnight_follower_heartbeat.py"
_SPEC = importlib.util.spec_from_file_location("heartbeat_1868_under_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
heartbeat = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = heartbeat
_SPEC.loader.exec_module(heartbeat)

_NOW = datetime(2026, 9, 10, 12, tzinfo=timezone.utc)
_SEAT = heartbeat.SeatSpec(9, "SIM", ["FOLLOWER"])


def _divergent_fill() -> heartbeat.Fill:
    return heartbeat.Fill("SIM", "long", 1, _NOW - timedelta(hours=1), "NQ")


def _check(monkeypatch: pytest.MonkeyPatch, master: list[heartbeat.Fill],
           follower: list[heartbeat.Fill], ct_positions: dict[str, list[heartbeat.CtPos]] | None):
    monkeypatch.setattr(
        heartbeat, "fetch_seat_fills", lambda *_: (master, {"FOLLOWER": follower})
    )
    return heartbeat.check_seat(None, _SEAT, _NOW, 60, 60, ct_positions)


def test_e1_divergence_is_suppressed_when_e3_positions_align(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    verdict = _check(
        monkeypatch, [_divergent_fill()], [],
        {"SIM": [heartbeat.CtPos("SIM", "NQ 09-26", 1)],
         "FOLLOWER": [heartbeat.CtPos("FOLLOWER", "NQ 09-26", 1)]},
    )

    assert not [v for v in verdict.per_follower if v.source == "fill" and v.status == "divergent"]
    assert "note: E1 replay mismatch on FOLLOWER/NQ suppressed:" in capsys.readouterr().err


def test_e1_divergence_is_deduplicated_by_e3_divergence(monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = _check(
        monkeypatch, [_divergent_fill()], [],
        {"SIM": [heartbeat.CtPos("SIM", "NQ 09-26", 1)], "FOLLOWER": []},
    )

    assert not [v for v in verdict.per_follower if v.source == "fill" and v.status == "divergent"]
    assert [finding[0] for finding in verdict.findings] == ["POSITION_DIVERGENT"]


def test_e1_divergence_is_kept_when_e3_is_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    e1 = heartbeat.FollowerVerdict("FOLLOWER", "NQ", "divergent", source="fill")
    e3 = heartbeat.FollowerVerdict("FOLLOWER", "NQ", "pending", source="position")
    monkeypatch.setattr(heartbeat, "evaluate_follower_propagation", lambda *_: [e1])
    monkeypatch.setattr(heartbeat, "evaluate_direct_positions", lambda *_: [e3])

    verdict = _check(monkeypatch, [], [], {"SIM": [heartbeat.CtPos("SIM", "NQ 09-26", 1)], "FOLLOWER": []})

    assert [(v.source, v.status, v.root) for v in verdict.per_follower] == [
        ("fill", "divergent", "NQ"),
        ("position", "pending", "NQ"),
    ]


def test_e1_divergence_remains_ungated_without_ct(monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = _check(monkeypatch, [_divergent_fill()], [], None)

    assert [(v.source, v.status, v.root) for v in verdict.per_follower] == [("fill", "divergent", "NQ")]


def test_e1_divergence_for_root_absent_from_trusted_ct_is_suppressed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    verdict = _check(
        monkeypatch, [_divergent_fill()], [],
        {"SIM": [heartbeat.CtPos("SIM", "ES 09-26", 1)], "FOLLOWER": []},
    )

    assert not [v for v in verdict.per_follower if v.source == "fill" and v.status == "divergent"]
    assert "E3 root absent under trusted CT attribution" in capsys.readouterr().err


def test_e1_divergence_for_root_absent_from_untrusted_ct_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(heartbeat, "_master_has_open_position", lambda *_: True)
    verdict = _check(monkeypatch, [_divergent_fill()], [], {"SIM": [], "FOLLOWER": []})

    assert [(v.source, v.status, v.root) for v in verdict.per_follower if v.source == "fill"] == [
        ("fill", "divergent", "NQ")
    ]


def test_malformed_only_master_ct_with_open_row_keeps_absent_root_e1_divergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(heartbeat, "_master_has_open_position", lambda *_: True)
    malformed_master = heartbeat.CtPos("SIM", "", 1)

    assert not heartbeat._seat_ct_attribution_trusted(None, _SEAT.strategy_id, [malformed_master])
    verdict = _check(
        monkeypatch, [_divergent_fill()], [],
        {"SIM": [malformed_master], "FOLLOWER": []},
    )

    assert [(v.source, v.status, v.root) for v in verdict.per_follower if v.source == "fill"] == [
        ("fill", "divergent", "NQ")
    ]


def test_malformed_only_master_ct_is_trusted_when_ralph_is_flat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(heartbeat, "_master_has_open_position", lambda *_: False)

    assert heartbeat._seat_ct_attribution_trusted(
        None, _SEAT.strategy_id, [heartbeat.CtPos("SIM", "", 1)]
    )


def test_well_formed_master_ct_skips_open_position_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        heartbeat, "_master_has_open_position",
        lambda *_: pytest.fail("well-formed CT attribution must not query live_positions"),
    )

    assert heartbeat._seat_ct_attribution_trusted(
        None, _SEAT.strategy_id, [heartbeat.CtPos("SIM", "NQ 09-26", 1)]
    )


def test_malformed_master_attribution_blocks_position_clear_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acknowledged: list[tuple[object, ...]] = []
    position_subject = "9:FOLLOWER:NQ:POSITION_DIVERGENT"
    _install_run_dependencies(monkeypatch, [position_subject], acknowledged)
    monkeypatch.setattr(heartbeat, "load_funded_seats", lambda *_: [_SEAT])
    monkeypatch.setattr(heartbeat, "fetch_seat_fills", lambda *_: ([], {"FOLLOWER": []}))
    monkeypatch.setattr(heartbeat, "_master_has_open_position", lambda *_: True)
    monkeypatch.setattr(
        heartbeat, "fetch_current_ct_positions",
        lambda *_: {"SIM": [heartbeat.CtPos("SIM", "", 1)], "FOLLOWER": []},
    )

    _, payload = heartbeat.run(None, 60, 1, 240, False, True, _NOW)

    assert position_subject not in payload["cleared"]
    assert acknowledged == []


def test_e1_unverifiable_remains_when_e3_positions_align(monkeypatch: pytest.MonkeyPatch) -> None:
    malformed = heartbeat.Fill("SIM", None, 1, _NOW - timedelta(hours=1), "NQ")
    verdict = _check(
        monkeypatch, [malformed], [],
        {"SIM": [heartbeat.CtPos("SIM", "NQ 09-26", 1)],
         "FOLLOWER": [heartbeat.CtPos("FOLLOWER", "NQ 09-26", 1)]},
    )

    assert [(v.source, v.status) for v in verdict.per_follower if v.source == "fill"] == [
        ("fill", "unverifiable")
    ]


def test_position_subject_clear_requires_successful_ct_read() -> None:
    position_subject = "9:FOLLOWER:NQ:POSITION_DIVERGENT"
    e1_subject = "9:FOLLOWER:NQ:DIVERGENT"

    assert not heartbeat._is_clear_eligible(position_subject, {9}, True, False)
    assert heartbeat._is_clear_eligible(position_subject, {9}, True, True)
    assert heartbeat._is_clear_eligible(e1_subject, {9}, False, False)


def _install_run_dependencies(monkeypatch: pytest.MonkeyPatch, open_subjects: list[str],
                              acknowledged: list[tuple[object, ...]]) -> None:
    @contextmanager
    def get_db():
        yield object()

    dedup = SimpleNamespace(
        acknowledge_sync=lambda *args, **kwargs: acknowledged.append((*args, kwargs)),
        classify_fire_sync=lambda *_: "new",
        list_open_subjects_sync=lambda _: open_subjects,
        record_fire_sync=lambda *_: None,
    )
    monkeypatch.setitem(sys.modules, "src.database.connection", SimpleNamespace(get_db=get_db))
    monkeypatch.setitem(sys.modules, "src.live._alert_dedup", dedup)
    monkeypatch.setitem(sys.modules, "src.live.session", SimpleNamespace(cme_globex_open=lambda _: True))


def test_ct_failure_surfaces_copier_alarm_clears_e1_but_keeps_position_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acknowledged: list[tuple[object, ...]] = []
    e1_subject = "9:FOLLOWER:NQ:DIVERGENT"
    position_subject = "9:FOLLOWER:NQ:POSITION_DIVERGENT"
    _install_run_dependencies(monkeypatch, [e1_subject, position_subject], acknowledged)
    monkeypatch.setattr(heartbeat, "load_funded_seats", lambda *_: [_SEAT])
    monkeypatch.setattr(heartbeat, "fetch_seat_fills", lambda *_: ([], {"FOLLOWER": []}))
    monkeypatch.setattr(
        heartbeat, "fetch_current_ct_positions",
        lambda *_: (_ for _ in ()).throw(RuntimeError("CT unavailable")),
    )

    _, payload = heartbeat.run(None, 60, 1, 240, False, True, _NOW)

    assert [finding["type"] for finding in payload["surfaced"]] == ["COPIER_UNREACHABLE"]
    assert payload["cleared"] == [e1_subject]
    assert acknowledged == [(heartbeat._ALERT_TYPE, e1_subject, {"cooldown_minutes": 240})]
    assert position_subject not in payload["cleared"]


def test_empty_ct_attribution_pages_and_keeps_open_position_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acknowledged: list[tuple[object, ...]] = []
    position_subject = "9:FOLLOWER:NQ:POSITION_DIVERGENT"
    _install_run_dependencies(monkeypatch, [position_subject], acknowledged)
    monkeypatch.setattr(heartbeat, "load_funded_seats", lambda *_: [_SEAT])
    monkeypatch.setattr(heartbeat, "fetch_seat_fills", lambda *_: ([_divergent_fill()], {"FOLLOWER": []}))
    monkeypatch.setattr(heartbeat, "_master_has_open_position", lambda *_: True)
    monkeypatch.setattr(heartbeat, "fetch_current_ct_positions", lambda *_: {})

    _, payload = heartbeat.run(None, 60, 1, 240, False, True, _NOW)

    assert any(
        finding["type"] == "POSITION_DIVERGENT" and finding["follower"] == "(master)"
        for finding in payload["surfaced"]
    )
    assert position_subject not in payload["cleared"]
    assert acknowledged == []


def test_clear_sweep_acknowledges_with_classification_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acknowledged: list[tuple[object, ...]] = []
    subject = "9:FOLLOWER:NQ:DIVERGENT"
    _install_run_dependencies(monkeypatch, [subject], acknowledged)
    monkeypatch.setattr(heartbeat, "load_funded_seats", lambda *_: [_SEAT])
    monkeypatch.setattr(heartbeat, "check_seat", lambda *_: heartbeat.SeatVerdict(9, "SIM", ["FOLLOWER"]))

    _, payload = heartbeat.run(None, 60, 1, 37, False, False, _NOW)

    assert payload["cleared"] == [subject]
    assert acknowledged == [(heartbeat._ALERT_TYPE, subject, {"cooldown_minutes": 37})]


def test_ct_position_read_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def fake_fetch(_: list[str]) -> dict[str, list[heartbeat.CtPos]]:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("Client not ready")
        return {"SIM": []}

    monkeypatch.setattr(heartbeat, "_fetch_ct_positions_async", fake_fetch)
    monkeypatch.setattr(heartbeat.time, "sleep", lambda _: None)

    assert heartbeat.fetch_current_ct_positions(["SIM"]) == {"SIM": []}
    assert attempts == 3


def test_ct_position_read_stops_retries_at_wall_clock_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    async def fake_fetch(_: list[str]) -> dict[str, list[heartbeat.CtPos]]:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("Client not ready")

    monotonic_values = iter([100.0, 175.0])
    monkeypatch.setattr(heartbeat, "_fetch_ct_positions_async", fake_fetch)
    monkeypatch.setattr(
        heartbeat, "time",
        SimpleNamespace(
            monotonic=lambda: next(monotonic_values),
            sleep=lambda _: pytest.fail("must not sleep past deadline"),
        ),
    )

    with pytest.raises(RuntimeError, match="Client not ready"):
        heartbeat.fetch_current_ct_positions(["SIM"])
    assert attempts == 1


def test_ct_position_read_reraises_after_three_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def fake_fetch(_: list[str]) -> dict[str, list[heartbeat.CtPos]]:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("Client not ready")

    monkeypatch.setattr(heartbeat, "_fetch_ct_positions_async", fake_fetch)
    monkeypatch.setattr(heartbeat.time, "sleep", lambda _: None)

    with pytest.raises(RuntimeError, match="Client not ready"):
        heartbeat.fetch_current_ct_positions(["SIM"])
    assert attempts == 3


def test_ct_position_read_caps_each_hanging_attempt_at_25_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait_timeouts: list[float] = []
    sleeps: list[float] = []

    async def fake_wait_for(awaitable, *, timeout: float):
        wait_timeouts.append(timeout)
        awaitable.close()
        raise asyncio.TimeoutError()

    # The first and second capped attempts consume 25 seconds but remain inside
    # the 75-second retry deadline. The third re-raises without another clock read.
    monotonic_values = iter([100.0, 125.0, 150.0])
    monkeypatch.setattr(asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr(
        heartbeat, "time",
        SimpleNamespace(monotonic=lambda: next(monotonic_values), sleep=sleeps.append),
    )

    with pytest.raises(asyncio.TimeoutError):
        heartbeat.fetch_current_ct_positions(["SIM"])

    assert wait_timeouts == [25, 25, 25]
    assert sleeps == [5, 5]
