"""Hermetic #1660 Phase 1 shadow-ledger tests.

The ledger is observational only: its task scheduling or persistence failures may
never change CrossTrade dispatch control flow.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.live.execution_ledger import ShadowExecutionLedger, build_transport_record


async def _drain() -> None:
    for _ in range(8):
        await asyncio.sleep(0)


@pytest.fixture
def captured_writers(monkeypatch):
    from src.live import execution_ledger

    writes: list[tuple[str, dict]] = []

    def write_intent(_factory, record, *, logger):
        writes.append(("intent", record))
        return True

    def write_attempt(_factory, record, *, logger):
        writes.append(("attempt", record))
        return True

    monkeypatch.setattr(execution_ledger, "persist_intent", write_intent)
    monkeypatch.setattr(execution_ledger, "persist_transport_attempt", write_attempt)
    return writes


def test_attempt_waits_for_its_intent_anchor_and_persists_in_order(captured_writers):
    async def scenario():
        ledger = ShadowExecutionLedger(session_factory=object)
        intent = ledger.begin_intent(
            source_account="SimCT-Tradeify-3",
            canonical_contract="M2K 09-26",
            requested_action="Sell",
            requested_quantity=2,
        )
        ledger.record_transport(intent, outcome="Sent")

        await _drain()
        assert captured_writers == [], "no live_orders anchor means no durable FK-safe write"

        ledger.resolve_live_order(intent, 101)
        await ledger.drain_for_test()

        assert [kind for kind, _ in captured_writers] == ["intent", "attempt"]
        assert captured_writers[0][1]["live_order_id"] == 101
        assert captured_writers[1][1]["execution_intent_id"] == intent.id
        assert captured_writers[1][1]["attempt_number"] == 1

    asyncio.run(scenario())


def test_retries_share_one_intent_and_write_sequential_attempt_numbers(captured_writers):
    async def scenario():
        ledger = ShadowExecutionLedger(session_factory=object)
        intent = ledger.begin_intent(
            source_account="SimCT-Tradeify-3",
            canonical_contract="M2K 09-26",
            requested_action="Sell",
            requested_quantity=2,
        )
        ledger.record_transport(intent, outcome="Rejected", error="quote unavailable")
        ledger.record_transport(intent, outcome="Sent")
        ledger.resolve_live_order(intent, 101)
        await ledger.drain_for_test()

        attempts = [record for kind, record in captured_writers if kind == "attempt"]
        assert [record["execution_intent_id"] for record in attempts] == [intent.id, intent.id]
        assert [record["attempt_number"] for record in attempts] == [1, 2]
        assert [record["transport_state"] for record in attempts] == ["rejected", "accepted"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("outcome", "expected_state", "has_accepted_at", "has_completed_at"),
    [
        ("Sent", "accepted", True, False),
        ("Rejected", "rejected", False, True),
        ("Unknown", "uncertain", False, False),
        ("Exception", "uncertain", False, False),
    ],
)
def test_transport_receipts_preserve_acknowledgement_not_fill(
    captured_writers, outcome, expected_state, has_accepted_at, has_completed_at
):
    async def scenario():
        ledger = ShadowExecutionLedger(session_factory=object)
        intent = ledger.begin_intent(
            source_account="SimCT-Tradeify-3",
            canonical_contract="M2K 09-26",
            requested_action="Sell",
            requested_quantity=2,
        )
        ledger.record_transport(intent, outcome=outcome, error="webhook failed")
        ledger.resolve_live_order(intent, 101)
        await ledger.drain_for_test()

        record = next(record for kind, record in captured_writers if kind == "attempt")
        assert record["transport_state"] == expected_state
        assert (record["transport_accepted_at"] is not None) is has_accepted_at
        assert (record["completed_at"] is not None) is has_completed_at
        assert "fill" not in record["transport_response"].lower()

    asyncio.run(scenario())


def test_writer_failure_and_saturation_never_raise_or_write_fk_orphans(monkeypatch):
    from src.live import execution_ledger

    def failed_intent(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    attempted: list[dict] = []
    monkeypatch.setattr(execution_ledger, "persist_intent", failed_intent)
    monkeypatch.setattr(
        execution_ledger,
        "persist_transport_attempt",
        lambda _factory, record, *, logger: attempted.append(record) or True,
    )

    async def scenario():
        ledger = ShadowExecutionLedger(session_factory=object)
        intent = ledger.begin_intent(
            source_account="SimCT-Tradeify-3",
            canonical_contract="M2K 09-26",
            requested_action="Sell",
            requested_quantity=2,
        )
        ledger.record_transport(intent, outcome="Unknown")
        ledger.resolve_live_order(intent, 101)
        await ledger.drain_for_test()
        assert attempted == [], "failed intent must prevent an FK-violating attempt write"

        saturated = ShadowExecutionLedger(session_factory=object, max_in_flight=0)
        saturated_intent = saturated.begin_intent(
            source_account="SimCT-Tradeify-3",
            canonical_contract="M2K 09-26",
            requested_action="Sell",
            requested_quantity=2,
        )
        saturated.record_transport(saturated_intent, outcome="Sent")
        saturated.resolve_live_order(saturated_intent, 101)
        await _drain()
        assert saturated_intent.intent_task is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "secret",
    [
        "https://crosstrade.example/webhook?key=secret",
        "secret_key=super-secret",
        "Authorization: Bearer super-secret",
        "raw signal: command=place; account=secret",
    ],
)
def test_transport_receipt_scrubs_urls_signal_and_secret_material(secret):
    record = build_transport_record(
        execution_intent_id="f43d2ad6-b204-455c-8b19-2a1d74ed32d2",
        attempt_number=1,
        outcome="Exception",
        error=secret,
        attempted_at=datetime(2026, 9, 2, tzinfo=timezone.utc),
    )
    assert secret not in record["transport_response"]
    for forbidden in ("https://", "super-secret", "secret_key", "raw signal", "command=place"):
        assert forbidden not in record["transport_response"].lower()


def test_executor_wiring_is_entry_only_and_does_not_touch_generic_webhook():
    """The Phase 1 seam is limited to CrossTrade normal entries in _send_order_now."""
    source = (Path(__file__).parents[1] / "src/live/executor.py").read_text()
    method = source[source.index("    async def _send_order_now("):source.index("    def _record_order(")]
    assert "execution_ledger" in method
    assert "_execute_crosstrade" in method
    assert "send_webhook" not in method
    assert "_execute_tradovate" in method
