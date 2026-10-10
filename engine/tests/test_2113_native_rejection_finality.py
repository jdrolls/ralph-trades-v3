"""#2113: durable native-rejection finality for CrossTrade Market entries.

Production 2026-10-08: CrossTrade Market entries (live_orders 25402-25425) reached
NinjaTrader and were natively Rejected ("There is no market data available to
drive the simulation engine"). No fill ever existed, yet the orders stayed
``Uncertain`` and their strategies stayed ``unconfirmed_entry_quarantined``
forever because:

1. NT reports a CrossTrade short entry from flat as ``Sell`` (not ``SellShort``),
   and finality refused that vocabulary outright;
2. nothing ever wrote ``execution_intents.native_order_id``, so no rejection
   could be durably correlated; and
3. no executor path released the quarantine after a durable native rejection.

These tests pin the three-part fix: a strict reconciler-side rejection linker,
finality admitting ``Sell`` only through that durable link, and an executor
quarantine release that fails closed on any fill evidence or DB error.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


finality = _load("_t2113_finality", "services/nt-webhook/finality.py")
reconciler = _load("_t2113_reconciler", "services/nt-webhook/reconciler.py")

UTC = timezone.utc
# Shape of the verified production row: SimRalph-60 / ZF DEC26 / Market Sell /
# no OCO / qty 1 / Rejected ~20s after Initialized.
CREATED = datetime(2026, 10, 8, 13, 30, 24, 327000, tzinfo=UTC)  # live_order 25410 intent.created_at
ACCEPTED = CREATED + timedelta(seconds=10.088)  # transport_accepted_at (25410 timings)
NATIVE_ID = "1f7c0277aa4e41cdad085310b2665fae"
ACCOUNT = "SimRalph-60"


# ---------------------------------------------------------------------------
# B. finality: Sell short-entry rejection counts only through a durable link
# ---------------------------------------------------------------------------


def _intent(**changes):
    values = dict(
        id="00000000-0000-0000-0000-000000002113", live_order_id=25410,
        account=ACCOUNT, contract="ZF.v.0", action="Sell", quantity=1,
        created_at=CREATED, status="Uncertain", enabled_alert_seat=True,
    )
    values.update(changes)
    return finality.Intent(**values)


def _rejection(**changes):
    values = dict(
        id="rejection:1", kind="rejection", account=ACCOUNT, contract="ZF DEC26",
        side="Sell", quantity=1, occurred_at=CREATED + timedelta(seconds=22),
        reason=None, native_order_id=NATIVE_ID,
    )
    values.update(changes)
    return finality.Evidence(**values)


def test_sell_short_entry_rejection_with_durable_native_order_id_is_rejected():
    outcome = finality.finality_for_intent(
        _intent(native_order_id=NATIVE_ID), [_rejection()],
        now=CREATED + timedelta(hours=1),
    )
    assert (outcome.state, outcome.status) == ("rejected", "Rejected")
    assert outcome.reason == "native_order_rejected"
    assert outcome.evidence_ids == ("rejection:1",)


def test_sell_rejection_without_native_order_id_is_never_terminal():
    source = _intent()  # native_order_id NULL, decision_fingerprint NULL
    before = finality.finality_for_intent(source, [_rejection()], now=CREATED + timedelta(seconds=30))
    after = finality.finality_for_intent(source, [_rejection()], now=CREATED + timedelta(hours=1))
    assert before.state == "pending"
    assert after.state == "uncertain"
    assert after.reason == "settlement_expired_without_native_finality"
    # Tuple-only exit vocabulary is not even admitted as correlation evidence.
    assert not finality._tuple_matches(source, _rejection())


def test_sell_rejection_with_different_native_order_id_is_not_admitted():
    source = _intent(native_order_id="another-native-order")
    assert not finality.evidence_matches(source, _rejection())
    outcome = finality.finality_for_intent(source, [_rejection()], now=CREATED + timedelta(hours=1))
    assert outcome.state != "rejected"


def test_sell_rejection_cannot_finalize_a_buy_intent_even_when_linked():
    source = _intent(action="Buy", native_order_id=NATIVE_ID)
    assert not finality.evidence_matches(source, _rejection())


def test_buytocover_is_never_entry_vocabulary_even_when_linked():
    source = _intent(action="Buy", native_order_id=NATIVE_ID)
    assert not finality.evidence_matches(source, _rejection(side="BuyToCover"))


def test_linked_rejection_with_unlinked_tuple_fill_is_ambiguous_not_rejected():
    # A tuple-shaped fill in the window may be this source order's real entry
    # under another native ID. A rejection must never hide it.
    fill = finality.Evidence(
        id="fill:9", kind="fill", account=ACCOUNT, contract="ZF DEC26", side="Short",
        quantity=1, occurred_at=CREATED + timedelta(seconds=5),
        native_order_id=None,  # no durable identity: neither linked nor a known mismatch
    )
    outcome = finality.finality_for_intent(
        _intent(native_order_id=NATIVE_ID), [_rejection(), fill],
        now=CREATED + timedelta(hours=1),
    )
    assert outcome.state == "ambiguous"
    assert outcome.reason == "native_rejection_with_uncorrelated_fill"


class _PersistCursor:
    def __init__(self, current):
        self.calls = []
        self._fetches = [current]

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if any(token in sql for token in (
            "UPDATE live_orders", "UPDATE execution_intents", "INSERT INTO execution_finality_events",
        )):
            self._fetches.append({"id": 1})

    def fetchone(self):
        return self._fetches.pop(0)


def test_persist_allows_uncertain_settlement_expiry_to_become_rejected():
    cur = _PersistCursor({"live_status": "Uncertain", "filled_at": None, "finality_state": "uncertain"})
    outcome = finality.Outcome("rejected", "Rejected", "native_order_rejected", ("rejection:1",), True)
    assert finality._persist_outcome(cur, _intent(native_order_id=NATIVE_ID), outcome)
    live_update = next(params for sql, params in cur.calls if "UPDATE live_orders" in sql)
    assert live_update[0] == "Rejected" and live_update[-1] == "Uncertain"
    intent_update = next(params for sql, params in cur.calls if "UPDATE execution_intents" in sql)
    assert intent_update[0] == "rejected" and intent_update[-1] == "uncertain"


def test_repair_lane_reselects_uncertain_rows_for_durable_re_evaluation():
    # The repair lane is what turns the persisted settlement-expired row into
    # Rejected once the linker writes native_order_id.
    sql = finality._INTENTS_SQL
    assert "status = 'Uncertain' OR finality_state IN ('uncertain', 'ambiguous')" in sql
    assert "ei.native_order_id" in sql


def test_repair_lane_cannot_be_starved_by_unpersistable_or_unlinked_rows():
    # Prod 2026-10-08: 28 Discarded + 2 Filled + 37 older Uncertain rows filled
    # the 20-row oldest-first repair batch, so newly linked rejections were
    # never re-evaluated. Unwritable statuses are excluded; linked and unlinked
    # rows each get a reserved, per-pass-rotated share of the budget.
    sql = finality._INTENTS_SQL
    repairable = sql[sql.index("repairable AS ("):sql.index("repair_linked AS (")]
    assert "status IN ('Sent', 'Pending', 'PartiallyFilled', 'Uncertain', 'Filled', 'Rejected')" in repairable
    assert "date_trunc('minute', NOW())" in repairable
    assert "WHERE durably_linked" in sql and "WHERE NOT durably_linked" in sql
    assert sql.count("ORDER BY rotation_key, id") == 2


def test_repair_budget_reserves_both_sub_lanes_and_sums_to_the_repair_budget(monkeypatch):
    for budget in (2, 19, 20, 21):
        monkeypatch.setattr(finality, "UNCERTAIN_REPAIR_BATCH_SIZE", budget)
        fresh, linked, unlinked = finality._intents_sql_params()
        assert fresh == finality.FRESH_INTENT_BATCH_SIZE
        assert linked + unlinked == budget and linked >= unlinked >= 1


def test_single_slot_repair_budget_alternates_between_sub_lanes(monkeypatch):
    monkeypatch.setattr(finality, "UNCERTAIN_REPAIR_BATCH_SIZE", 1)
    base = datetime(2026, 10, 8, 18, 0, tzinfo=timezone.utc)
    served = {finality._intents_sql_params(base + timedelta(minutes=m))[1:] for m in range(2)}
    assert served == {(1, 0), (0, 1)}


# ---------------------------------------------------------------------------
# A. reconciler linker — pure admission rules
# ---------------------------------------------------------------------------


def _intent_row(**changes):
    row = dict(
        intent_id="00000000-0000-0000-0000-000000002113", live_order_id=25410,
        source_account=ACCOUNT, canonical_contract="ZF.v.0", requested_action="Sell",
        requested_quantity=1, created_at=CREATED, native_order_id=None,
        accepted_at=ACCEPTED, live_strategy_id=60,
    )
    row.update(changes)
    return row


def _event(state, seconds, **changes):
    row = dict(
        order_id=NATIVE_ID, account=ACCOUNT, instrument="ZF DEC26", order_type="Market",
        order_action="Sell", order_state=state, oco_id="", quantity=1,
        nt_time=CREATED + timedelta(seconds=seconds),
    )
    row.update(changes)
    return row


# Verified production timings for live_order 25410 (#1646 dispatch interval):
# intent.created_at 13:30:24.327 (pre-dispatch), native Initialized 13:30:33.818,
# transport_accepted_at 13:30:34.415 (written after the HTTP call returns).
ZF_LIFECYCLE = [_event("Initialized", 9.491), _event("Submitted", 9.6), _event("Rejected", 29.5)]


def test_continuous_intent_contract_resolves_through_production_resolver():
    # Production intents store the continuous id (1652/1652 over 14 days).
    assert finality.intent_resolved_contract("ZF.v.0", CREATED) == "ZF 2026-12"
    assert finality.intent_resolved_contract("YM.v.0", CREATED) == "YM 2026-12"
    # Dated identities pass through unchanged; malformed ones fail closed.
    assert finality.intent_resolved_contract("ZF 12-26", CREATED) == "ZF 2026-12"
    assert finality.intent_resolved_contract("zf.v.0", CREATED) is None
    assert finality.intent_resolved_contract("ZF.v.0", None) is None


def test_ym_continuous_intent_links_ym_dec26_native(monkeypatch):
    # Index quarterly rule: YM.v.0 on 2026-10-08 is the DEC26 contract.
    row = _intent_row(canonical_contract="YM.v.0")
    events = [{**event, "instrument": "YM DEC26"} for event in ZF_LIFECYCLE]
    summary = reconciler._summarize_native_order(events)
    assert reconciler._native_order_is_linkable_rejection(row, summary)
    assert reconciler._intent_contract_for_link(row) == ("YM 2026-12", None)
    wrong_month = reconciler._summarize_native_order([{**event, "instrument": "YM MAR27"} for event in ZF_LIFECYCLE])
    assert not reconciler._native_order_is_linkable_rejection(row, wrong_month)


def test_resolver_import_failure_fails_closed(monkeypatch):
    def broken():
        raise ImportError("engine package unavailable")

    monkeypatch.setattr(finality, "_production_instrument_for_nt", broken)
    monkeypatch.setitem(sys.modules, "finality", finality)
    assert finality.intent_resolved_contract("ZF.v.0", CREATED) is None
    row = _intent_row()
    assert reconciler._intent_contract_for_link(row) == (None, "contract_unresolved")
    assert not reconciler._native_order_is_linkable_rejection(row, reconciler._summarize_native_order(ZF_LIFECYCLE))
    # Finality cannot tuple-match an unresolvable intent either.
    assert not finality._tuple_matches(_intent(native_order_id=NATIVE_ID), _rejection())


def test_roll_boundary_disagreement_between_created_and_accepted_is_refused():
    # YM rolls DEC26 -> MAR27 on 2026-12-15 under the production resolver.
    created = datetime(2026, 12, 14, 23, 59, 59, 500000, tzinfo=UTC)
    row = _intent_row(canonical_contract="YM.v.0", created_at=created,
                      accepted_at=created + timedelta(seconds=1.5))
    assert reconciler._intent_contract_for_link(row) == (None, "roll_boundary_ambiguity")
    same_day = _intent_row(canonical_contract="YM.v.0", created_at=created - timedelta(hours=1),
                           accepted_at=created - timedelta(hours=1) + timedelta(seconds=1.5))
    assert reconciler._intent_contract_for_link(same_day) == ("YM 2026-12", None)


def test_finality_continuous_intent_with_linked_native_id_is_rejected():
    source = _intent(contract="ZF.v.0", native_order_id=NATIVE_ID)
    assert finality._tuple_matches(source, _rejection())
    outcome = finality.finality_for_intent(source, [_rejection()], now=CREATED + timedelta(hours=1))
    assert (outcome.state, outcome.status) == ("rejected", "Rejected")


def test_native_order_summary_shape_matches_production_zf_rejection():
    summary = reconciler._summarize_native_order(ZF_LIFECYCLE)
    assert summary is not None
    assert reconciler._native_order_shape_matches(_intent_row(), summary)
    assert reconciler._native_order_is_linkable_rejection(_intent_row(), summary)


@pytest.mark.parametrize("change", [
    {"order_type": "Limit"},
    {"oco_id": "oco-1"},
    {"quantity": 2},
    {"order_action": "BuyToCover"},
    {"instrument": "ZF MAR27"},
])
def test_non_entry_or_mismatched_native_shape_is_not_linkable(change):
    events = [{**event, **change} for event in ZF_LIFECYCLE]
    summary = reconciler._summarize_native_order(events)
    assert summary is None or not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)


def test_sell_shaped_bracket_exit_with_oco_is_not_linked_but_counts_as_competitor():
    events = [{**event, "oco_id": "bracket-oco", "order_type": "StopMarket"} for event in ZF_LIFECYCLE]
    summary = reconciler._summarize_native_order(events)
    assert summary is not None
    assert reconciler._native_order_shape_matches(_intent_row(), summary)
    assert not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)


def test_sellshort_and_buy_are_entry_compatible_and_sell_is_not_buy():
    sellshort = reconciler._summarize_native_order(
        [{**event, "order_action": "SellShort"} for event in ZF_LIFECYCLE]
    )
    assert reconciler._native_order_is_linkable_rejection(_intent_row(), sellshort)
    buy = reconciler._summarize_native_order([{**event, "order_action": "Buy"} for event in ZF_LIFECYCLE])
    assert reconciler._native_order_is_linkable_rejection(_intent_row(requested_action="Buy"), buy)
    assert not reconciler._native_order_shape_matches(_intent_row(requested_action="Buy"), reconciler._summarize_native_order(ZF_LIFECYCLE))


def test_native_order_with_fill_lifecycle_is_never_linkable_as_rejection():
    summary = reconciler._summarize_native_order(ZF_LIFECYCLE[:2] + [_event("Filled", 4)])
    assert not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)
    summary = reconciler._summarize_native_order(ZF_LIFECYCLE + [_event("PartFilled", 24)])
    assert not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)


def _interval():
    return reconciler._dispatch_interval(_intent_row())


def test_dispatch_interval_is_created_at_to_accepted_plus_two_seconds():
    assert _interval() == (CREATED, ACCEPTED + timedelta(seconds=2))
    assert reconciler._dispatch_interval(_intent_row(accepted_at=None)) is None
    assert reconciler._dispatch_interval(_intent_row(accepted_at=CREATED - timedelta(seconds=1))) is None


def test_sol_manual_order_predating_dispatch_is_never_linked():
    # Cross-vendor repro: a manual OCO-free Market order Initialized at
    # created_at-20s and Rejected at -10s fit the old symmetric window.
    manual = [
        _event("Initialized", -20, order_id="MANUAL"),
        _event("Submitted", -19.9, order_id="MANUAL"),
        _event("Rejected", -10, order_id="MANUAL"),
    ]
    summary = reconciler._summarize_native_order(manual)
    assert not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)
    assert reconciler._native_orders_created_in_interval(manual, _interval()) == []


def test_native_order_with_any_event_before_created_at_is_not_linkable():
    straddling = [_event("Initialized", -1)] + ZF_LIFECYCLE[1:]
    summary = reconciler._summarize_native_order(straddling)
    assert not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)
    assert reconciler._native_orders_created_in_interval(straddling, _interval()) == []


def test_native_order_first_seen_after_acceptance_grace_is_not_linkable():
    after = 10.088 + reconciler.DISPATCH_ACCEPTANCE_GRACE_SECONDS + 0.5
    late = [_event("Initialized", after), _event("Rejected", after + 20)]
    summary = reconciler._summarize_native_order(late)
    assert not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)
    # Inside the 2s grace is still this dispatch.
    within = [_event("Initialized", 11.5), _event("Rejected", 31)]
    assert reconciler._native_order_is_linkable_rejection(
        _intent_row(), reconciler._summarize_native_order(within),
    )


def test_first_event_must_be_creation_state():
    rejected_first = [_event("Rejected", 9.5)]
    summary = reconciler._summarize_native_order(rejected_first)
    assert not reconciler._native_order_is_linkable_rejection(_intent_row(), summary)


def test_any_second_native_order_created_in_interval_is_reported():
    other = [
        _event("Initialized", 9.7, order_id="OTHER", order_action="Buy", instrument="ES DEC26",
               order_type="Limit", oco_id=""),
    ]
    created = reconciler._native_orders_created_in_interval(ZF_LIFECYCLE + other, _interval())
    assert sorted(order_id for order_id, _ in created) == sorted([NATIVE_ID, "OTHER"])
    bracket_leg = [_event("Initialized", 9.8, order_id="LEG", order_type="StopMarket", oco_id="oco-9")]
    created = reconciler._native_orders_created_in_interval(ZF_LIFECYCLE + bracket_leg, _interval())
    assert len(created) == 2


def test_inconsistent_native_lifecycle_is_not_summarized():
    mixed = ZF_LIFECYCLE[:2] + [_event("Rejected", 23, order_action="Buy")]
    assert reconciler._summarize_native_order(mixed) is None


def test_linker_runs_isolated_before_finality_in_reconciler_main():
    import ast

    tree = ast.parse((ROOT / "services" / "nt-webhook" / "reconciler.py").read_text())
    main_guard = next(
        node for node in tree.body if isinstance(node, ast.If)
        and any(isinstance(item, ast.Constant) and item.value == "__main__" for item in ast.walk(node.test))
    )
    order = [
        node.value.func.id for node in main_guard.body
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
    ]
    # Relative order only: other passes (e.g. #2097 reconcile_fill_webhook_gaps)
    # may follow. The linker must run after fill matching and before finality.
    required = [
        "reconcile_once", "link_native_entry_rejections_observe", "reconcile_entry_finality_observe",
    ]
    assert all(name in order for name in required)
    assert [order.index(name) for name in required] == sorted(order.index(name) for name in required)
    observer = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == "link_native_entry_rejections_observe")
    assert any(isinstance(node, ast.ExceptHandler) for node in ast.walk(observer))


def test_linker_observer_swallows_and_logs_failures(monkeypatch, caplog):
    import logging

    def broken_connect(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(reconciler.psycopg2, "connect", broken_connect)
    with caplog.at_level(logging.ERROR, logger="nt-reconciler"):
        assert reconciler.link_native_entry_rejections_observe() is None
    assert "native_rejection_link_failed" in caplog.text


# ---------------------------------------------------------------------------
# A. reconciler linker — PostgreSQL integration (RALPH_TEST_PG=docker)
# ---------------------------------------------------------------------------


def _reservation_migration_body():
    path = ROOT / "scripts" / "migrate_2026-10-09_2134_dispatch_reservations.sql"
    return "\n".join(
        line for line in path.read_text().splitlines()
        if not line.startswith("\\set") and line.strip() not in {"BEGIN;", "COMMIT;"}
    )


@pytest.fixture
def pg():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import psycopg2

    schema = "t2113_link_" + uuid.uuid4().hex
    conn = psycopg2.connect(
        dbname=os.environ["POSTGRES_DB"], user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute("""
                CREATE TABLE sim_accounts (id integer PRIMARY KEY, name text NOT NULL, broker_account_name text);
                CREATE TABLE live_strategies (
                    id integer PRIMARY KEY, sim_account_id integer NOT NULL,
                    is_enabled boolean NOT NULL DEFAULT TRUE,
                    orphan_quarantined_at timestamp without time zone,
                    orphan_recovery_suppressed boolean NOT NULL DEFAULT FALSE
                );
                CREATE TABLE live_orders (
                    id integer PRIMARY KEY, created_at timestamp without time zone NOT NULL,
                    live_strategy_id integer NOT NULL, contract_symbol text NOT NULL,
                    action text NOT NULL, quantity integer NOT NULL, effective_account text,
                    status text NOT NULL, signal_reason text
                );
                CREATE TABLE live_positions (
                    id integer PRIMARY KEY, live_strategy_id integer NOT NULL, effective_account text,
                    contract_symbol text NOT NULL, opened_at timestamp without time zone NOT NULL,
                    closed_at timestamp without time zone, quantity integer NOT NULL,
                    stop_order_id text, take_profit_order_id text
                );
                CREATE TABLE execution_intents (
                    id uuid PRIMARY KEY, live_order_id integer NOT NULL UNIQUE,
                    source_account text NOT NULL, canonical_contract text NOT NULL,
                    requested_action text NOT NULL, requested_quantity integer NOT NULL,
                    created_at timestamptz NOT NULL,
                    finality_state text NOT NULL DEFAULT 'pending', native_order_id text
                );
                CREATE TABLE execution_transport_attempts (
                    id bigserial PRIMARY KEY, execution_intent_id uuid NOT NULL,
                    transport_state text NOT NULL, transport_accepted_at timestamptz
                );
                CREATE TABLE nt_executions (
                    id bigserial PRIMARY KEY, execution_id text NOT NULL, order_id text,
                    account text NOT NULL, instrument text NOT NULL, side text NOT NULL,
                    price numeric, quantity numeric, nt_time timestamptz NOT NULL,
                    matched_order_id integer, matched_position_id integer
                );
                CREATE TABLE nt_order_events (
                    id bigserial PRIMARY KEY, order_id text NOT NULL, account text NOT NULL,
                    instrument text NOT NULL, order_type text, order_action text,
                    order_state text NOT NULL, oco_id text, quantity integer,
                    nt_time timestamptz NOT NULL
                );
                INSERT INTO sim_accounts VALUES (1, 'SimRalph-60', 'SimRalph-60'),
                                                (2, 'SimRalph-61', 'SimRalph-61');
                -- Exclusive seats by default: one enabled strategy per account.
                INSERT INTO live_strategies VALUES (60, 1, TRUE), (61, 2, TRUE);
            """)
            # #2134: the real migration creates the reservation table.
            cur.execute(_reservation_migration_body())
        conn.autocommit = False
        yield conn
    finally:
        conn.rollback()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()


def _seed_intent(pg, *, order_id=25410, created=CREATED, action="Sell", quantity=1,
                 native_order_id=None, finality_state="uncertain", status="Uncertain",
                 strategy_id=60, contract="ZF.v.0", account=ACCOUNT, accepted=None,
                 accepted_attempt=True, lo_contract="ZF.v.0"):
    intent_id = str(uuid.uuid4())
    accepted = accepted or created + (ACCEPTED - CREATED)
    transport_state = "accepted" if accepted_attempt else "unknown"
    accepted = accepted if accepted_attempt else None
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (order_id, created.replace(tzinfo=None), strategy_id, lo_contract, action, quantity, account, status,
             "entry_short" if action == "Sell" else "entry_long"),
        )
        cur.execute(
            "INSERT INTO execution_intents VALUES (%s::uuid,%s,%s,%s,%s,%s,%s,%s,%s)",
            (intent_id, order_id, account, contract, action, quantity, created, finality_state,
             native_order_id),
        )
        cur.execute(
            "INSERT INTO execution_transport_attempts "
            "(execution_intent_id, transport_state, transport_accepted_at) "
            "VALUES (%s::uuid, %s, %s)", (intent_id, transport_state, accepted),
        )
    pg.commit()
    return intent_id


def _seed_native(pg, events):
    with pg.cursor() as cur:
        for event in events:
            cur.execute(
                "INSERT INTO nt_order_events (order_id, account, instrument, order_type, order_action, "
                "order_state, oco_id, quantity, nt_time) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (event["order_id"], event["account"], event["instrument"], event["order_type"],
                 event["order_action"], event["order_state"], event["oco_id"], event["quantity"],
                 event["nt_time"]),
            )
    pg.commit()


def _link(pg):
    import psycopg2.extras

    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        stats = reconciler.link_native_entry_rejections(cur, now=CREATED + timedelta(hours=1))
    pg.commit()
    return stats


def _native_id_for(pg, intent_id):
    with pg.cursor() as cur:
        cur.execute("SELECT native_order_id FROM execution_intents WHERE id = %s::uuid", (intent_id,))
        return cur.fetchone()[0]


def test_pg_links_production_shaped_zf_sell_rejection(pg):
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 1
    assert _native_id_for(pg, intent_id) == NATIVE_ID
    # Idempotent: a second pass neither rewrites nor reports a conflict.
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["conflict"] == 0
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_two_native_candidates_for_one_intent_is_ambiguous(pg):
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    _seed_native(pg, [{**event, "order_id": "second-native"} for event in ZF_LIFECYCLE])
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["ambiguous"] == 1
    assert _native_id_for(pg, intent_id) is None


def test_pg_one_native_order_matching_two_intents_is_ambiguous(pg):
    first = _seed_intent(pg)
    second = _seed_intent(pg, order_id=25411, created=CREATED + timedelta(seconds=2), strategy_id=61)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0
    assert _native_id_for(pg, first) is None and _native_id_for(pg, second) is None


def test_pg_already_filled_native_order_is_not_linked(pg):
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO nt_executions (execution_id, order_id, account, instrument, side, price, "
            "quantity, nt_time) VALUES ('x1', %s, %s, 'ZF DEC26', 'Short', 108.5, 1, %s)",
            (NATIVE_ID, ACCOUNT, CREATED + timedelta(seconds=4)),
        )
    pg.commit()
    stats = _link(pg)
    assert stats["linked"] == 0
    assert _native_id_for(pg, intent_id) is None


def test_pg_existing_different_native_order_id_is_never_overwritten(pg):
    intent_id = _seed_intent(pg, native_order_id="previously-linked")
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["conflict"] == 1
    assert _native_id_for(pg, intent_id) == "previously-linked"


def test_pg_open_position_on_seat_blocks_sell_link(pg):
    # A Sell on a seat with an open long is exit vocabulary, not a flat entry.
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_positions VALUES (1, 60, %s, 'ZF.v.0', %s, NULL, 1, NULL, NULL)",
            (ACCOUNT, (CREATED - timedelta(minutes=10)).replace(tzinfo=None)),
        )
    pg.commit()
    stats = _link(pg)
    assert stats["linked"] == 0
    assert _native_id_for(pg, intent_id) is None


def test_pg_other_source_order_on_same_seat_blocks_link(pg):
    intent_id = _seed_intent(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (25499,%s,61,'ZF.v.0','Buy',1,%s,'Sent','exit')",
            ((CREATED + timedelta(seconds=10)).replace(tzinfo=None), ACCOUNT),
        )
    pg.commit()
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0
    assert _native_id_for(pg, intent_id) is None


def test_pg_native_id_already_owned_by_another_intent_is_not_reused(pg):
    _seed_intent(pg, order_id=25300, created=CREATED - timedelta(hours=2), native_order_id=NATIVE_ID,
                 finality_state="rejected", status="Rejected")
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0
    assert _native_id_for(pg, intent_id) is None


def test_pg_sol_manual_order_predating_dispatch_is_not_linked(pg):
    """Cross-vendor repro: manual OCO-free Market Initialized -20s / Rejected -10s."""
    intent_id = _seed_intent(pg)
    _seed_native(pg, [
        _event("Initialized", -20, order_id="MANUAL"),
        _event("Submitted", -19.9, order_id="MANUAL"),
        _event("Rejected", -10, order_id="MANUAL"),
    ])
    stats = _link(pg)
    assert stats["linked"] == 0
    assert _native_id_for(pg, intent_id) is None


def test_pg_manual_predating_order_does_not_block_the_real_dispatch_order(pg):
    # Predating orders are not this dispatch's orders; the one order created
    # inside [created_at, accepted+2s] is still uniquely identified.
    intent_id = _seed_intent(pg)
    _seed_native(pg, [_event("Initialized", -20, order_id="MANUAL"), _event("Rejected", -10, order_id="MANUAL")])
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 1
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_native_first_seen_after_acceptance_grace_is_not_linked(pg):
    intent_id = _seed_intent(pg)
    after = 10.088 + reconciler.DISPATCH_ACCEPTANCE_GRACE_SECONDS + 0.5
    _seed_native(pg, [_event("Initialized", after), _event("Rejected", after + 20)])
    stats = _link(pg)
    assert stats["linked"] == 0
    assert _native_id_for(pg, intent_id) is None


def test_pg_second_non_oco_order_of_any_shape_in_interval_is_ambiguous(pg):
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    _seed_native(pg, [_event("Initialized", 9.8, order_id="OTHER", order_action="Buy",
                             instrument="ES DEC26", order_type="Limit")])
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["ambiguous"] == 1
    assert _native_id_for(pg, intent_id) is None


def test_pg_shared_seat_is_not_linked(pg):
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET sim_account_id = 1 WHERE id = 61")
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["refused"] == 1
    assert _native_id_for(pg, intent_id) is None


def test_pg_disabled_second_strategy_keeps_seat_exclusive(pg):
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET sim_account_id = 1, is_enabled = FALSE WHERE id = 61")
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link(pg)["linked"] == 1
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_shared_seat_cotenant_dispatch_overlapping_is_not_linked(pg):
    """A co-tenant whose dispatch covers the native order: refused (exclusivity + reverse uniqueness)."""
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET sim_account_id = 1 WHERE id = 61")
    pg.commit()
    intent_id = _seed_intent(pg)
    other_id = _seed_intent(pg, order_id=25499, strategy_id=61, action="Buy",
                            contract="ES 12-26", created=CREATED + timedelta(seconds=1))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link(pg)["linked"] == 0
    assert _native_id_for(pg, intent_id) is None
    assert _native_id_for(pg, other_id) is None


def test_pg_unaccepted_competitor_intent_two_hours_earlier_blocks_link(pg):
    """An open-ended (never-accepted, non-terminal) dispatch may have created the
    native order at any later time; age alone must not drop it from reverse
    uniqueness (Sol round 2)."""
    _seed_intent(pg, order_id=25300, created=CREATED - timedelta(hours=2),
                 accepted_attempt=False, finality_state="pending", status="Sent")
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["ambiguous"] == 1
    assert _native_id_for(pg, intent_id) is None


def test_pg_locally_rejected_unaccepted_intent_still_blocks(pg):
    """Sol round 3: a lost webhook response (send_webhook -> CrossTradeAPIError)
    is recorded as live_orders.status Rejected, so local status is not proof the
    order never reached NinjaTrader."""
    _seed_intent(pg, order_id=25300, created=CREATED - timedelta(hours=2),
                 accepted_attempt=False, finality_state="pending", status="Rejected")
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["ambiguous"] == 1
    assert _native_id_for(pg, intent_id) is None


def test_pg_finality_terminal_unaccepted_intent_does_not_block(pg):
    _seed_intent(pg, order_id=25300, created=CREATED - timedelta(hours=2),
                 accepted_attempt=False, finality_state="rejected", status="Rejected")
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link(pg)["linked"] == 1
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_real_25410_shape_with_continuous_contract_links(pg):
    """Exact production shape: intent ZF.v.0 created 13:30:24.327Z, native
    'ZF DEC26' Initialized +9.491s then Rejected, accepted +10.088s."""
    assert CREATED == datetime(2026, 10, 8, 13, 30, 24, 327000, tzinfo=UTC)
    intent_id = _seed_intent(pg, contract="ZF.v.0", accepted=CREATED + timedelta(seconds=10.088))
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 1, stats
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_dated_canonical_contract_still_links(pg):
    intent_id = _seed_intent(pg, contract="ZF 12-26")
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link(pg)["linked"] == 1
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_resolver_failure_is_refused_and_logged(pg, monkeypatch, caplog):
    import logging

    def broken():
        raise ImportError("engine package unavailable")

    monkeypatch.setattr(finality, "_production_instrument_for_nt", broken)
    monkeypatch.setitem(sys.modules, "finality", finality)
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    with caplog.at_level(logging.WARNING, logger="nt-reconciler"):
        stats = _link(pg)
    assert stats["linked"] == 0 and stats["refused"] == 1
    assert _native_id_for(pg, intent_id) is None
    assert "native_rejection_link_refused" in caplog.text and "reason=contract_unresolved" in caplog.text


def test_pg_every_refusal_is_logged_with_a_reason(pg, caplog):
    import logging

    intent_id = _seed_intent(pg)
    _seed_native(pg, [{**event, "order_type": "Limit"} for event in ZF_LIFECYCLE])
    with caplog.at_level(logging.WARNING, logger="nt-reconciler"):
        stats = _link(pg)
    assert stats["refused"] == 1
    assert _native_id_for(pg, intent_id) is None
    assert "reason=shape_or_lifecycle" in caplog.text


def test_pg_linked_rejection_drives_finality_to_rejected(pg):
    """End to end on persisted rows: linker → finality pure decision → Rejected."""
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    _link(pg)
    source = _intent(id=intent_id, native_order_id=_native_id_for(pg, intent_id))
    rejection = finality._as_evidence({
        "id": 1, "account": ACCOUNT, "contract": "ZF DEC26", "side": "Sell", "quantity": 1,
        "occurred_at": CREATED + timedelta(seconds=23), "reason": None,
        "decision_fingerprint": None, "native_order_id": NATIVE_ID,
    }, "rejection")
    outcome = finality.finality_for_intent(source, [rejection], now=CREATED + timedelta(hours=1))
    assert outcome.state == "rejected"


# ---------------------------------------------------------------------------
# A2. #2134 shared seats: durable pre-dispatch reservations
# ---------------------------------------------------------------------------

RESERVED_AT = CREATED + timedelta(milliseconds=120)  # pre-send, after intent.created_at
EPOCH = CREATED - timedelta(hours=2)  # dispatcher started well before the lookback


MAIN_DISPATCHER = "00000000-0000-0000-0000-00000000d15a"


def _seed_dispatcher(pg, dispatcher_id=MAIN_DISPATCHER, *, started=CREATED - timedelta(hours=6),
                     beats_until=CREATED + timedelta(minutes=30), every_seconds=30, skip=None):
    """Register a dispatcher and its ~30s heartbeats; ``skip`` = (start, end) gap."""
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO execution_dispatchers (id, host, pid, started_at, registered_at, heartbeat_at) "
            "VALUES (%s::uuid, 'ralph-live', 4242, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
            (dispatcher_id, started, started, beats_until),
        )
        cur.execute(
            "INSERT INTO execution_dispatcher_heartbeats (dispatcher_id, beat_at) "
            "SELECT %s::uuid, beat FROM generate_series(%s::timestamptz, %s::timestamptz, "
            "make_interval(secs => %s)) AS beat "
            "WHERE %s::timestamptz IS NULL OR NOT (beat > %s::timestamptz AND beat < %s::timestamptz) "
            "ON CONFLICT DO NOTHING",
            (dispatcher_id, started, beats_until, every_seconds,
             None if skip is None else skip[0], None if skip is None else skip[0],
             None if skip is None else skip[1]),
        )
    pg.commit()


def _seed_reservation(pg, intent_id, *, strategy_id=60, account=ACCOUNT, contract="ZF.v.0",
                      resolved="ZF 12-26", action="Sell", quantity=1, reserved_at=RESERVED_AT,
                      started=EPOCH, attempt=1, dispatcher_id=MAIN_DISPATCHER):
    if dispatcher_id == MAIN_DISPATCHER:
        _seed_dispatcher(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO execution_dispatch_reservations (id, execution_intent_id, live_strategy_id, "
            "source_account, canonical_contract, resolved_contract, requested_action, requested_quantity, "
            "dispatch_attempt, dispatcher_started_at, dispatcher_pid, dispatcher_id, reserved_at) "
            "VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, 4242, %s::uuid, %s)",
            (str(uuid.uuid4()), intent_id, strategy_id, account, contract, resolved, action, quantity,
             attempt, started, dispatcher_id, reserved_at),
        )
    pg.commit()


def _share_seat(pg, *, enabled=True):
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET sim_account_id = 1, is_enabled = %s WHERE id = 61", (enabled,))
    pg.commit()


def _link_logged(pg, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="nt-reconciler"):
        return _link(pg)


def test_pg_shared_seat_with_reservations_and_quiet_cotenant_links(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link_logged(pg, caplog)
    assert stats["linked"] == 1, caplog.text
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_real_simralph148_shape_ym_links_despite_mym_cotenant(pg, caplog):
    """Prod 2026-10-08 shared seat SimRalph-148: strategy 620 YM.v.0 Buy (live_order
    25405, 13:30:28.037Z) and co-tenant 784 MYM.v.0 Buy (live_order 25417,
    13:35:47.549Z), both stuck Uncertain. MYM is a different root (never an alias
    of YM), so its in-lookback dispatch cannot have created the YM native order."""
    account = "SimRalph-148"
    created = datetime(2026, 10, 8, 13, 30, 28, 37000, tzinfo=UTC)
    with pg.cursor() as cur:
        cur.execute("INSERT INTO sim_accounts VALUES (148, 'SimRalph-148', 'SimRalph-148')")
        cur.execute("INSERT INTO live_strategies VALUES (620, 148, TRUE), (784, 148, TRUE), (539, 148, FALSE)")
    pg.commit()
    ym = _seed_intent(pg, order_id=25405, created=created, action="Buy", strategy_id=620,
                      contract="YM.v.0", account=account, lo_contract="YM.v.0")
    mym_created = datetime(2026, 10, 8, 13, 35, 47, 549000, tzinfo=UTC)
    mym = _seed_intent(pg, order_id=25417, created=mym_created, action="Buy", strategy_id=784,
                       contract="MYM.v.0", account=account, lo_contract="MYM.v.0")
    _seed_reservation(pg, ym, strategy_id=620, account=account, contract="YM.v.0",
                      resolved="YM 12-26", action="Buy", reserved_at=created + timedelta(milliseconds=90))
    _seed_reservation(pg, mym, strategy_id=784, account=account, contract="MYM.v.0",
                      resolved="MYM 12-26", action="Buy",
                      reserved_at=mym_created + timedelta(milliseconds=90))
    # 784 is itself stuck (quarantined) on MYM: a quarantined co-tenant only
    # blocks the roots it has traded.
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET orphan_quarantined_at = %s WHERE id = 784",
                    (mym_created.replace(tzinfo=None),))
    pg.commit()
    ym_native = "a1b2c3d4ym"
    _seed_native(pg, [
        {**_event("Initialized", 0, order_id=ym_native), "account": account, "instrument": "YM DEC26",
         "order_action": "Buy", "nt_time": created + timedelta(seconds=9.2)},
        {**_event("Rejected", 0, order_id=ym_native), "account": account, "instrument": "YM DEC26",
         "order_action": "Buy", "nt_time": created + timedelta(seconds=28)},
    ])
    stats = _link_logged(pg, caplog)
    assert _native_id_for(pg, ym) == ym_native, caplog.text
    assert _native_id_for(pg, mym) is None
    assert stats["linked"] == 1


def test_pg_shared_seat_without_reservation_is_refused(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link_logged(pg, caplog)
    assert stats["linked"] == 0 and stats["refused"] == 1
    assert "reason=reservation_missing" in caplog.text
    assert _native_id_for(pg, intent_id) is None


def test_pg_shared_seat_reservation_tuple_mismatch_is_refused(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, quantity=2)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=reservation_mismatch" in caplog.text


def test_pg_shared_seat_pre_cutover_dispatcher_is_refused(pg, caplog):
    # The dispatcher started inside the co-tenant lookback: an earlier process
    # (possibly pre-#2134 code) may have dispatched for a co-tenant unreserved.
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    late = "00000000-0000-0000-0000-0000000000a7"
    _seed_dispatcher(pg, late, started=CREATED - timedelta(minutes=5))
    _seed_reservation(pg, intent_id, started=CREATED - timedelta(minutes=5), dispatcher_id=late)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_pre_cutover" in caplog.text
    assert _native_id_for(pg, intent_id) is None


def test_pg_shared_seat_cotenant_reservation_in_lookback_is_refused(pg, caplog):
    # A co-tenant dispatch reserved 6 minutes earlier whose intent was dropped
    # (no execution_intents row) is invisible to reverse uniqueness but not here.
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_reservation(pg, None, strategy_id=61, reserved_at=CREATED - timedelta(minutes=6))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_cotenant_activity" in caplog.text
    assert _native_id_for(pg, intent_id) is None


def test_pg_shared_seat_unresolved_cotenant_reservation_counts_as_same_root(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_reservation(pg, None, strategy_id=61, contract="ES.v.0", resolved=None,
                      reserved_at=CREATED - timedelta(minutes=1))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_cotenant_activity" in caplog.text


def test_pg_shared_seat_cotenant_live_order_exit_is_refused(pg, caplog):
    # Exits/flattens are not reserved; their live_orders row (any kind, any
    # account attribution) inside the lookback refuses the shared-seat link.
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (25499,%s,61,'ZF.v.0','Buy',1,NULL,'Filled','exit_tp')",
            ((CREATED - timedelta(minutes=10)).replace(tzinfo=None),),
        )
    pg.commit()
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_cotenant_activity" in caplog.text
    assert _native_id_for(pg, intent_id) is None


def test_pg_shared_seat_cotenant_position_activity_is_refused(pg, caplog):
    # A co-tenant position on the root closed 3h earlier: an unobservable
    # closeposition could still have emitted a native order.
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_positions VALUES (7, 61, NULL, 'ZF.v.0', %s, %s, 1, NULL, NULL)",
            ((CREATED - timedelta(hours=5)).replace(tzinfo=None),
             (CREATED - timedelta(hours=3)).replace(tzinfo=None)),
        )
    pg.commit()
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_cotenant_activity" in caplog.text


def test_pg_shared_seat_disabled_cotenant_position_is_refused(pg, caplog):
    # Disabled-but-recent co-tenants still count.
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute("INSERT INTO live_strategies VALUES (62, 1, FALSE)")
        cur.execute(
            "INSERT INTO live_positions VALUES (8, 62, NULL, 'ZF.v.0', %s, NULL, 1, NULL, NULL)",
            ((CREATED - timedelta(days=2)).replace(tzinfo=None),),
        )
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0


def _seed_execution(pg, *, execution_id, at, matched_order_id=None, matched_position_id=None,
                    instrument="ZF DEC26", side="Long"):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO nt_executions (execution_id, order_id, account, instrument, side, price, "
            "quantity, nt_time, matched_order_id, matched_position_id) "
            "VALUES (%s, %s, %s, %s, %s, 108.5, 1, %s, %s, %s)",
            (execution_id, execution_id + "-order", ACCOUNT, instrument, side, at,
             matched_order_id, matched_position_id),
        )
    pg.commit()


def test_pg_shared_seat_unattributed_execution_in_window_is_refused(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_execution(pg, execution_id="orphan1", at=CREATED - timedelta(minutes=5))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_cotenant_activity" in caplog.text
    assert "unattributed_executions" in caplog.text


def test_pg_shared_seat_old_unmatched_own_exit_does_not_block(pg, caplog):
    """Prod shape (efficacy dry run 2026-10-09): 25405 on SimRalph-148 was blocked
    only by nt_executions 50401/50582, strategy 620's own exits (live_positions
    22497/22559 closed seconds later) that the fill reconciler never matched.
    With no co-tenant activity on the root in 24h they cannot be co-tenant
    exposure, so they no longer refuse the link."""
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_positions VALUES (22559, 60, %s, 'ZF.v.0', %s, %s, 1, NULL, NULL)",
            (ACCOUNT, (CREATED - timedelta(hours=18)).replace(tzinfo=None),
             (CREATED - timedelta(hours=17, minutes=29)).replace(tzinfo=None)),
        )
    pg.commit()
    _seed_execution(pg, execution_id="50582", side="Short",
                    at=CREATED - timedelta(hours=17, minutes=29, seconds=6))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 1, caplog.text
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_shared_seat_cotenant_matched_execution_in_horizon_is_refused(pg, caplog):
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (24001,%s,61,'ES.v.0','Buy',1,NULL,'Filled','entry_long')",
            ((CREATED - timedelta(hours=30)).replace(tzinfo=None),),
        )
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    # Matched to a co-tenant order (whose contract text is a different root —
    # broker truth on THIS root wins) 6h earlier.
    _seed_execution(pg, execution_id="co1", at=CREATED - timedelta(hours=6), matched_order_id=24001)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "cotenant_executions" in caplog.text


def test_pg_shared_seat_cotenant_order_on_root_within_24h_is_refused(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (24002,%s,61,'ZF.v.0','Buy',1,%s,'Rejected','entry_long')",
            ((CREATED - timedelta(hours=6)).replace(tzinfo=None), ACCOUNT),
        )
    pg.commit()
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "cotenant_orders_horizon" in caplog.text


def test_pg_shared_seat_cotenant_reservation_on_root_within_24h_is_refused(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_reservation(pg, None, strategy_id=61, reserved_at=CREATED - timedelta(hours=3),
                      started=CREATED - timedelta(hours=4))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "cotenant_reservations_horizon" in caplog.text


def test_pg_shared_seat_own_older_reservation_does_not_block(pg, caplog):
    # The 24h horizon is co-tenant only; this strategy's own earlier dispatch
    # (3h ago) is covered by the exclusive-path guards.
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_reservation(pg, None, strategy_id=60, reserved_at=CREATED - timedelta(hours=3),
                      started=CREATED - timedelta(hours=4))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 1, caplog.text


def test_pg_shared_seat_quarantined_cotenant_on_root_is_refused(pg, caplog):
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (20001,%s,61,'ZF.v.0','Buy',1,%s,'Uncertain','entry_long')",
            ((CREATED - timedelta(days=5)).replace(tzinfo=None), ACCOUNT),
        )
        cur.execute("UPDATE live_strategies SET orphan_quarantined_at = %s WHERE id = 61",
                    ((CREATED - timedelta(days=5)).replace(tzinfo=None),))
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "cotenant_quarantined" in caplog.text


def test_pg_shared_seat_recovery_suppressed_cotenant_on_root_is_refused(pg, caplog):
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (20002,%s,61,'ZF.v.0','Buy',1,%s,'Filled','entry_long')",
            ((CREATED - timedelta(days=5)).replace(tzinfo=None), ACCOUNT),
        )
        cur.execute("UPDATE live_strategies SET orphan_recovery_suppressed = TRUE WHERE id = 61")
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "cotenant_quarantined" in caplog.text


def test_pg_shared_seat_own_matched_execution_does_not_block(pg, caplog):
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (25001,%s,60,'ZF.v.0','Buy',1,%s,'Filled','entry_long')",
            ((CREATED - timedelta(hours=6)).replace(tzinfo=None), ACCOUNT),
        )
        cur.execute(
            "INSERT INTO nt_executions (execution_id, order_id, account, instrument, side, price, "
            "quantity, nt_time, matched_order_id) VALUES ('own1', 'yy', %s, 'ZF DEC26', 'Long', 108.5, 1, %s, 25001)",
            (ACCOUNT, CREATED - timedelta(hours=6)),
        )
    pg.commit()
    # That earlier own entry was reserved (post-cutover entries must be).
    _seed_reservation(pg, None, action="Buy", reserved_at=CREATED - timedelta(hours=6, seconds=8),
                      started=CREATED - timedelta(hours=7))
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 1, caplog.text


def test_pg_shared_seat_other_root_cotenant_activity_does_not_block(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_reservation(pg, None, strategy_id=61, contract="ES.v.0", resolved="ES 12-26",
                      action="Buy", reserved_at=CREATED - timedelta(minutes=2))
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_positions VALUES (9, 61, NULL, 'ES.v.0', %s, NULL, 1, NULL, NULL)",
            ((CREATED - timedelta(minutes=2)).replace(tzinfo=None),),
        )
    pg.commit()
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 1, caplog.text


def test_pg_shared_seat_canary_lease_is_refused(pg, caplog):
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute(
            "CREATE TABLE copy_path_canary_leases (run_id text PRIMARY KEY, account text NOT NULL, "
            "symbol_root text NOT NULL, acquired_at timestamptz NOT NULL, expires_at timestamptz NOT NULL, "
            "released_at timestamptz)"
        )
        cur.execute(
            "INSERT INTO copy_path_canary_leases VALUES ('r1', %s, 'NQ', %s, %s, NULL)",
            (ACCOUNT, CREATED - timedelta(minutes=3), CREATED + timedelta(minutes=5)),
        )
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_cotenant_activity" in caplog.text


def _assert_finality_not_rejected(pg, intent_id):
    """Sol's repro asserted linker linked=1 AND finality=rejected; prove neither."""
    assert _native_id_for(pg, intent_id) is None
    source = _intent(id=intent_id, native_order_id=_native_id_for(pg, intent_id))
    rejection = finality._as_evidence({
        "id": 1, "account": ACCOUNT, "contract": "ZF DEC26", "side": "Sell", "quantity": 1,
        "occurred_at": CREATED + timedelta(seconds=29.5), "reason": None,
        "decision_fingerprint": None, "native_order_id": NATIVE_ID,
    }, "rejection")
    outcome = finality.finality_for_intent(source, [rejection], now=CREATED + timedelta(hours=1))
    assert outcome.state != "rejected"


def test_pg_sol_f1_concurrent_registered_dispatcher_refuses(pg, caplog):
    """Sol round 1 F1: a second (rollback/legacy) dispatcher alive in the span
    whose async ledger write was lost can own the sole matching rejection."""
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_dispatcher(pg, "00000000-0000-0000-0000-0000000000b2",
                     started=CREATED - timedelta(hours=1))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_multiple_dispatchers" in caplog.text
    _assert_finality_not_rejected(pg, intent_id)


def test_pg_sol_f1_dead_previous_dispatcher_does_not_block(pg, caplog):
    # A dispatcher whose last heartbeat precedes the span (normal restart) is gone.
    _share_seat(pg)
    old = "00000000-0000-0000-0000-0000000000b3"
    _seed_dispatcher(pg, old, started=CREATED - timedelta(hours=10),
                     beats_until=CREATED - timedelta(hours=7))
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 1, caplog.text


def test_pg_sol_f1_heartbeat_gap_in_span_refuses(pg, caplog):
    _share_seat(pg)
    gappy = "00000000-0000-0000-0000-0000000000b4"
    _seed_dispatcher(pg, gappy, started=CREATED - timedelta(hours=2),
                     skip=(CREATED - timedelta(minutes=10), CREATED - timedelta(minutes=6)))
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, dispatcher_id=gappy)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=shared_seat_dispatcher_unproven" in caplog.text and "heartbeat_gap" in caplog.text
    _assert_finality_not_rejected(pg, intent_id)


def test_pg_sol_f1_heartbeat_not_current_refuses(pg, caplog):
    _share_seat(pg)
    stale = "00000000-0000-0000-0000-0000000000b5"
    _seed_dispatcher(pg, stale, started=CREATED - timedelta(hours=2), beats_until=CREATED)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, dispatcher_id=stale)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "heartbeat_not_current" in caplog.text


def test_pg_sol_f1_unregistered_dispatcher_refuses(pg, caplog):
    _share_seat(pg)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, dispatcher_id="00000000-0000-0000-0000-0000000000b6")
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "dispatcher_unregistered" in caplog.text


def test_pg_sol_f1_unreserved_entry_after_cutover_refuses(pg, caplog):
    """Sol round 1 F1(b): an unreserved sender (legacy dispatcher whose intent
    write was lost) leaves a live_orders entry with no reservation. Here it is
    this strategy's own row 3h earlier, so no co-tenant rule sees it."""
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (25002,%s,60,'ZF.v.0','Sell',1,%s,'Uncertain','entry_short')",
            ((CREATED - timedelta(hours=3)).replace(tzinfo=None), ACCOUNT),
        )
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "unreserved_entries" in caplog.text
    _assert_finality_not_rejected(pg, intent_id)


def test_pg_sol_f1_unreserved_entry_before_cutover_is_not_evidence(pg, caplog):
    # Pre-registration entries were legitimately unreserved (legacy code).
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders VALUES (25003,%s,60,'ZF.v.0','Sell',1,%s,'Filled','entry_short')",
            ((CREATED - timedelta(hours=7)).replace(tzinfo=None), ACCOUNT),
        )
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 1, caplog.text


def test_pg_sol_f1_simralph_test_account_never_links_shared(pg, caplog):
    with pg.cursor() as cur:
        cur.execute("INSERT INTO sim_accounts VALUES (9, 'SimRalph-Test', 'SimRalph-Test')")
        cur.execute("UPDATE live_strategies SET sim_account_id = 9")
    pg.commit()
    intent_id = _seed_intent(pg, account="SimRalph-Test")
    _seed_reservation(pg, intent_id, account="SimRalph-Test")
    _seed_native(pg, [{**event, "account": "SimRalph-Test"} for event in ZF_LIFECYCLE])
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "non_executor_test_account" in caplog.text


def test_pg_sol_f2_quarantined_cotenant_known_only_by_old_reservation_refuses(pg, caplog):
    """Sol round 1 F2: co-tenant crashed after quarantine + reservation + send
    but before live_orders. Its only trace is a >24h-old reservation on the
    same root; every horizon guard ignores it, the quarantine guard must not."""
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET orphan_quarantined_at = %s WHERE id = 61",
                    ((CREATED - timedelta(days=2)).replace(tzinfo=None),))
    pg.commit()
    _seed_reservation(pg, None, strategy_id=61, action="Buy",
                      reserved_at=CREATED - timedelta(days=2), started=CREATED - timedelta(days=3),
                      dispatcher_id="00000000-0000-0000-0000-0000000000c1")
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "cotenant_quarantined" in caplog.text
    _assert_finality_not_rejected(pg, intent_id)


def test_pg_sol_f2_quarantined_cotenant_without_any_root_refuses(pg, caplog):
    # Pre-#2134 crash: no reservation, no live_orders. Unknown root = same root.
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET orphan_recovery_suppressed = TRUE WHERE id = 61")
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "cotenant_quarantined" in caplog.text


def test_pg_sol_f2_quarantined_cotenant_root_from_positions_other_root_links(pg, caplog):
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET orphan_quarantined_at = %s WHERE id = 61",
                    ((CREATED - timedelta(days=2)).replace(tzinfo=None),))
        cur.execute(
            "INSERT INTO live_positions VALUES (31, 61, NULL, 'ES.v.0', %s, %s, 1, NULL, NULL)",
            ((CREATED - timedelta(days=3)).replace(tzinfo=None),
             (CREATED - timedelta(days=2)).replace(tzinfo=None)),
        )
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 1, caplog.text


def test_pg_shared_seat_existing_link_is_never_overwritten(pg):
    _share_seat(pg)
    intent_id = _seed_intent(pg, native_order_id="previously-linked")
    _seed_reservation(pg, intent_id)
    _seed_native(pg, ZF_LIFECYCLE)
    stats = _link(pg)
    assert stats["linked"] == 0 and stats["conflict"] == 1
    assert _native_id_for(pg, intent_id) == "previously-linked"


def test_pg_shared_seat_reservation_table_missing_is_refused(pg, caplog):
    _share_seat(pg)
    with pg.cursor() as cur:
        cur.execute("DROP TABLE execution_dispatch_reservations")
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=reservation_missing" in caplog.text


def test_pg_exclusive_seat_still_links_without_reservation_table(pg):
    with pg.cursor() as cur:
        cur.execute("DROP TABLE execution_dispatch_reservations")
    pg.commit()
    intent_id = _seed_intent(pg)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link(pg)["linked"] == 1
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def _wrong_resolver(monkeypatch, *, at_accepted=None):
    """Read-time resolver that disagrees with the write-time reservation."""
    def resolver():
        def resolve(text, ref_date=None):
            if at_accepted is not None and ref_date is not None and ref_date >= (ACCEPTED.replace(tzinfo=None)):
                return at_accepted
            return "ZF 03-27"
        return resolve

    monkeypatch.setattr(finality, "_production_instrument_for_nt", resolver)
    monkeypatch.setitem(sys.modules, "finality", finality)


def test_pg_reservation_resolved_contract_is_preferred_over_read_time(pg, monkeypatch):
    _wrong_resolver(monkeypatch)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, resolved="ZF 12-26")
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link(pg)["linked"] == 1
    assert _native_id_for(pg, intent_id) == NATIVE_ID


def test_pg_read_time_resolver_is_the_fallback_without_reservation_contract(pg, monkeypatch):
    _wrong_resolver(monkeypatch)
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, resolved=None)
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link(pg)["linked"] == 0  # falls back to ZF 03-27: shape mismatch
    assert _native_id_for(pg, intent_id) is None


def test_pg_roll_boundary_ambiguity_kept_with_reservation(pg, monkeypatch, caplog):
    _wrong_resolver(monkeypatch, at_accepted="ZF 06-27")
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, resolved="ZF 12-26")
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=roll_boundary_ambiguity" in caplog.text


def test_pg_disagreeing_reservations_for_one_intent_are_roll_ambiguous(pg, caplog):
    intent_id = _seed_intent(pg)
    _seed_reservation(pg, intent_id, resolved="ZF 12-26", attempt=1)
    _seed_reservation(pg, intent_id, resolved="ZF 03-27", attempt=2,
                      reserved_at=RESERVED_AT + timedelta(seconds=1))
    _seed_native(pg, ZF_LIFECYCLE)
    assert _link_logged(pg, caplog)["linked"] == 0
    assert "reason=roll_boundary_ambiguity" in caplog.text


def test_finality_prefers_reserved_contract_with_fallback(monkeypatch):
    _wrong_resolver(monkeypatch)
    rejection = _rejection(side="SellShort", native_order_id=None)
    assert finality._tuple_matches(_intent(reserved_contract="ZF 12-26"), rejection)
    assert not finality._tuple_matches(_intent(), rejection)  # read-time fallback → ZF 03-27
    # An unparseable reserved value falls back rather than matching anything.
    assert not finality._tuple_matches(_intent(reserved_contract="garbage"), rejection)


def test_pg_finality_attaches_single_reserved_contract(pg):
    one = _seed_intent(pg)
    two = _seed_intent(pg, order_id=25411, created=CREATED + timedelta(minutes=1))
    three = _seed_intent(pg, order_id=25412, created=CREATED + timedelta(minutes=2))
    _seed_reservation(pg, one, resolved="ZF 12-26")
    _seed_reservation(pg, two, resolved="ZF 12-26", attempt=1)
    _seed_reservation(pg, two, resolved="ZF 03-27", attempt=2)
    import psycopg2.extras

    intents = [_intent(id=one), _intent(id=two), _intent(id=three)]
    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        attached = finality._attach_reserved_contracts(cur, intents)
    by_id = {intent.id: intent.reserved_contract for intent in attached}
    assert by_id == {one: "ZF 12-26", two: None, three: None}


def test_finality_attach_is_noop_without_reservation_table(pg):
    import psycopg2.extras

    with pg.cursor() as cur:
        cur.execute("DROP TABLE execution_dispatch_reservations")
    pg.commit()
    intents = [_intent()]
    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        assert finality._attach_reserved_contracts(cur, intents) == intents


# ---------------------------------------------------------------------------
# C. executor quarantine release
# ---------------------------------------------------------------------------

from src.live import executor as ex_mod  # noqa: E402


class _Row:
    def __init__(self, **values):
        self.__dict__.update(values)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _ScriptedDB:
    """Scripted identity/evidence reads plus the #2113 round-3 late recheck.

    The late fill-evidence recheck (``AS late_evidence``) is answered from
    ``late_evidence`` (an int, or an Exception to raise) without consuming the
    scripted queue, and is recorded in ``events`` for call-order assertions.
    """

    def __init__(self, responses, *, raise_on=None, late_evidence=0, events=None):
        self.responses = list(responses)
        self.raise_on = raise_on
        self.late_evidence = late_evidence
        self.events = events if events is not None else []
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, statement, params=None):
        sql = str(statement)
        if "AS late_evidence" in sql:
            self.events.append("evidence_recheck")
            if isinstance(self.late_evidence, Exception):
                raise self.late_evidence
            return _Result([_Row(late_evidence=self.late_evidence)])
        self.sql.append((sql, params))
        if self.raise_on is not None and len(self.sql) == self.raise_on:
            raise RuntimeError("database unavailable")
        return _Result(self.responses.pop(0))


class _Strategy:
    def __init__(self):
        self.id = 60
        self.current_position = 0
        self.broker_account_name = ACCOUNT
        self.live_instrument_id = "ZF.v.0"
        self.instrument_id = "ZF.v.0"
        self.session = None
        self.follower_accounts = None
        self.orphan_quarantined_at = datetime.utcnow()
        self.orphan_recovery_suppressed = False


def _rejected_identity(**changes):
    values = dict(
        native_order_id=NATIVE_ID, finality_state="rejected", source_account=ACCOUNT,
        status="Rejected", live_strategy_id=60, created_at=CREATED.replace(tzinfo=None),
    )
    values.update(changes)
    return _Row(**values)


def _evidence(**changes):
    values = dict(executions=0, fill_events=0, rejection_events=1, open_positions=0, seat_fills=0)
    values.update(changes)
    return _Row(**values)


class _OrdersCT:
    """Strict CrossTrade /orders read for the seat account."""

    def __init__(self, orders=None, error=None, positions=None, positions_error=None,
                 events=None, on_orders=None):
        self.orders = [] if orders is None else orders
        self.error = error
        self.positions = [] if positions is None else positions
        self.positions_error = positions_error
        self.events = events if events is not None else []
        self.on_orders = on_orders
        self.calls = []
        self.position_calls = []

    async def get_orders(self, account_name=None, raise_on_degraded=False):
        self.calls.append((account_name, raise_on_degraded))
        self.events.append("orders_read")
        if self.on_orders is not None:
            self.on_orders(self)  # e.g. a delayed source fill lands mid-read
        if self.error is not None:
            raise self.error
        return list(self.orders)

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        self.position_calls.append((account_name, raise_on_degraded))
        self.events.append("positions_read")
        if self.positions_error is not None:
            raise self.positions_error
        return list(self.positions)


class _ReleaseHarness:
    broker = "crosstrade"

    def __init__(self, orders=None, orders_error=None, positions=None, positions_error=None,
                 events=None, on_orders=None):
        self.events = events if events is not None else []
        self.ct_trader = _OrdersCT(orders, orders_error, positions, positions_error,
                                   self.events, on_orders)
        self.cleared = []
        self._consecutive_failures = {}
        self._failure_pause_until = {}
        self._failure_recovery_until = {}

    # The real identity/evidence stage and round-3 late-evidence recheck run
    # against the scripted DB (#2134: both now off-loop via asyncio.to_thread).
    _native_rejection_identity_and_evidence = (
        ex_mod.StrategyExecutor._native_rejection_identity_and_evidence
    )
    _native_rejection_late_fill_evidence = ex_mod.StrategyExecutor._native_rejection_late_fill_evidence

    def _clear_orphan_state(self, strategy):
        self.events.append("clear")
        self.cleared.append(strategy.id)
        strategy.orphan_quarantined_at = None

    async def _clear_orphan_state_offloaded(self, strategy, **_snapshot):
        # #2134: the release awaits the off-loop clear; delegate so subclasses
        # overriding the sync clear keep exercising the same outcomes.
        self._clear_orphan_state(strategy)
        return strategy.orphan_quarantined_at is None

    # #2134 round 3: the release's structural gate-disturbance check.
    _orphan_gate_disturbed = ex_mod.StrategyExecutor._orphan_gate_disturbed
    _restore_orphan_gate = ex_mod.StrategyExecutor._restore_orphan_gate


def _patch_release_db(monkeypatch, factory):
    """#2134: release DB stages use bounded sessions; route both to the script."""
    monkeypatch.setattr(ex_mod, "get_db", factory)
    monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_kw: factory())


def _pending(strategy, order_db_id=25410):
    return {
        "strategy": strategy, "instrument": "ZF.v.0", "order_db_id": order_db_id,
        "quantity": 1, "action": "Sell", "_unconfirmed_entry_quarantined": True,
        "placed_at": datetime.utcnow() - timedelta(seconds=600), "broker": "crosstrade",
    }


def _release(monkeypatch, db, strategy=None, **harness_kwargs):
    harness = _ReleaseHarness(**harness_kwargs)
    strategy = strategy or _Strategy()
    _patch_release_db(monkeypatch, lambda: db)
    method = ex_mod.StrategyExecutor._release_native_rejected_entry.__get__(harness, type(harness))
    pending = _pending(strategy)
    return asyncio.run(method(pending)), harness, strategy, pending


def test_release_requires_strict_zero_working_orders_read(monkeypatch):
    released, harness, _, _ = _release(monkeypatch, _ScriptedDB([[_rejected_identity()], [_evidence()]]))
    assert released is True
    assert harness.ct_trader.calls == [(ACCOUNT, True)]


def _release_with_events(monkeypatch, *, late_evidence=0, **harness_kwargs):
    events = []
    db = _ScriptedDB([[_rejected_identity()], [_evidence()]], late_evidence=late_evidence, events=events)
    return _release(monkeypatch, db, events=events, **harness_kwargs) + (events,)


def test_clean_release_order_is_orders_then_positions_then_evidence_then_clear(monkeypatch):
    released, harness, strategy, _, events = _release_with_events(monkeypatch)
    assert released is True and strategy.orphan_quarantined_at is None
    assert events == ["orders_read", "positions_read", "evidence_recheck", "clear"]
    assert harness.ct_trader.position_calls == [(ACCOUNT, True)]  # strict read


def test_fill_landing_during_orders_read_seen_by_positions_read_keeps_quarantine(monkeypatch, caplog):
    import logging

    def delayed_fill(ct):
        ct.positions = [{"account": ACCOUNT, "instrument": "ZF DEC26", "quantity": -1}]

    with caplog.at_level(logging.WARNING):
        released, harness, strategy, _, events = _release_with_events(monkeypatch, on_orders=delayed_fill)
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None
    assert events == ["orders_read", "positions_read"]
    assert "native_rejection_release_refused: reason=broker_position" in caplog.text


def test_native_execution_appearing_after_orders_read_keeps_quarantine(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        released, harness, strategy, _, events = _release_with_events(monkeypatch, late_evidence=1)
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None
    assert events == ["orders_read", "positions_read", "evidence_recheck"]
    assert "native_rejection_release_refused: reason=late_fill_evidence" in caplog.text


def test_late_evidence_read_failure_keeps_quarantine(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        released, harness, _, _, _ = _release_with_events(
            monkeypatch, late_evidence=RuntimeError("database unavailable"),
        )
    assert released is False and harness.cleared == []
    assert "reason=late_fill_evidence" in caplog.text


def test_positions_read_failure_keeps_quarantine(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        released, harness, strategy, _, events = _release_with_events(
            monkeypatch, positions_error=RuntimeError("degraded /positions body"),
        )
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None
    assert events == ["orders_read", "positions_read"]
    assert "native_rejection_release_refused: reason=positions_read_failed" in caplog.text


def test_working_order_on_seat_account_keeps_quarantine(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        released, harness, strategy, pending = _release(
            monkeypatch, _ScriptedDB([[_rejected_identity()], [_evidence()]]),
            orders=[{"account": ACCOUNT, "instrument": "ZF DEC26", "state": "Working"}],
        )
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None
    assert "_native_rejection_released" not in pending
    assert "native_rejection_release_refused: reason=working_orders" in caplog.text


def test_failed_or_degraded_orders_read_keeps_quarantine(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        released, harness, strategy, _ = _release(
            monkeypatch, _ScriptedDB([[_rejected_identity()], [_evidence()]]),
            orders_error=RuntimeError("degraded /orders body"),
        )
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None
    assert "native_rejection_release_refused: reason=orders_read_failed" in caplog.text


def test_native_proven_rejection_releases_quarantine(monkeypatch, caplog):
    import logging

    db = _ScriptedDB([[_rejected_identity()], [_evidence()]])
    with caplog.at_level(logging.WARNING):
        released, harness, strategy, pending = _release(monkeypatch, db)
    assert released is True
    assert harness.cleared == [60]
    assert strategy.orphan_quarantined_at is None
    assert pending["_native_rejection_released"] is True
    assert (
        f"native_rejection_quarantine_released: strategy_id=60 live_order_id=25410 "
        f"native_order_id={NATIVE_ID}" in caplog.text
    )


def test_native_rejection_release_counts_toward_three_strike_failure_pause(monkeypatch):
    """A dead NT feed must not loop fire -> native reject -> release unbounded."""
    harness = _ReleaseHarness()
    _patch_release_db(monkeypatch, lambda: _ScriptedDB([[_rejected_identity()], [_evidence()]] * 3))
    method = ex_mod.StrategyExecutor._release_native_rejected_entry.__get__(harness, type(harness))
    for attempt in range(1, 4):
        strategy = _Strategy()
        assert asyncio.run(method(_pending(strategy))) is True
        assert harness._consecutive_failures[60] == attempt
        if attempt < 3:
            assert 60 not in harness._failure_pause_until
    assert harness._failure_pause_until[60] > 0
    assert harness._failure_recovery_until[60] == harness._failure_pause_until[60] + 60


@pytest.mark.parametrize("evidence", [
    _evidence(executions=1),
    _evidence(fill_events=1),
    _evidence(open_positions=1),
    _evidence(seat_fills=1),
    _evidence(rejection_events=0),
])
def test_any_fill_or_missing_rejection_evidence_keeps_quarantine(monkeypatch, evidence):
    released, harness, strategy, _ = _release(monkeypatch, _ScriptedDB([[_rejected_identity()], [evidence]]))
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None


@pytest.mark.parametrize("identity", [
    [],
    [_rejected_identity(), _rejected_identity()],
    [_rejected_identity(native_order_id=None)],
    [_rejected_identity(native_order_id="0")],
    [_rejected_identity(finality_state="uncertain")],
    [_rejected_identity(status="Uncertain")],
    [_rejected_identity(live_strategy_id=61)],
    [_rejected_identity(source_account="SimRalph-61")],
])
def test_unproven_native_rejection_identity_keeps_quarantine(monkeypatch, identity):
    released, harness, strategy, _ = _release(monkeypatch, _ScriptedDB([identity, [_evidence()]]))
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None


@pytest.mark.parametrize("raise_on", [1, 2])
def test_db_error_keeps_quarantine(monkeypatch, raise_on):
    db = _ScriptedDB([[_rejected_identity()], [_evidence()]], raise_on=raise_on)
    released, harness, strategy, _ = _release(monkeypatch, db)
    assert released is False and harness.cleared == []
    assert strategy.orphan_quarantined_at is not None


def test_nonzero_runtime_position_keeps_quarantine_without_db_read(monkeypatch):
    strategy = _Strategy()
    strategy.current_position = -1
    db = _ScriptedDB([[_rejected_identity()], [_evidence()]])
    released, harness, _, _ = _release(monkeypatch, db, strategy)
    assert released is False and harness.cleared == [] and db.sql == []


def test_deferred_clear_does_not_report_release(monkeypatch):
    class _DeferHarness(_ReleaseHarness):
        def _clear_orphan_state(self, strategy):
            self.cleared.append(strategy.id)  # e.g. suppressed close requires operator

    strategy = _Strategy()
    _patch_release_db(monkeypatch, lambda: _ScriptedDB([[_rejected_identity()], [_evidence()]]))
    harness = _DeferHarness()
    method = ex_mod.StrategyExecutor._release_native_rejected_entry.__get__(harness, type(harness))
    pending = _pending(strategy)
    assert asyncio.run(method(pending)) is False
    assert "_native_rejection_released" not in pending


# --- integration through the periodic CrossTrade pending loop ---------------


class _FlatCT:
    def __init__(self):
        self.calls = []
        self.flatten_calls = []

    async def get_positions(self, account, raise_on_degraded=False):
        self.calls.append(raise_on_degraded)
        return []

    async def flatten_position(self, *args, **kwargs):  # pragma: no cover - must not be called
        self.flatten_calls.append(args)
        return True


class _LoopHarness:
    broker = "crosstrade"

    def __init__(self, pending, released):
        self.ct_trader = _FlatCT()
        self.strategies = []
        self._pending_orders = [pending]
        self._flatten_pending = set()
        self._consecutive_failures = {}
        self._post_session_flatten_failures = {}
        self.quarantined_ids = []
        self.release_calls = 0
        self._released = released

    def _try_nt_execution_recovery(self, pending):
        return False

    def _try_nt_entry_only_recovery(self, pending):
        return False

    async def _release_native_rejected_entry(self, pending):
        self.release_calls += 1
        return self._released

    def _quarantine_unconfirmed_entry(self, strategy, instrument, order_db_id):
        self.quarantined_ids.append(order_db_id)
        return True

    async def _notify_flatten_deadline_missed(self, *args, **kwargs):
        return None

    async def _update_position_prices(self):
        return None

    # #2178: the post-session gate reads the forced-exit session seam.
    _exit_session = ex_mod.StrategyExecutor._exit_session


def _run_loop(monkeypatch, harness):
    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _no_sleep)
    check = ex_mod.StrategyExecutor._check_fills_crosstrade.__get__(harness, type(harness))
    asyncio.run(check())


def test_periodic_pending_loop_resolves_natively_rejected_entry(monkeypatch):
    pending = _pending(_Strategy())
    harness = _LoopHarness(pending, released=True)
    _run_loop(monkeypatch, harness)
    assert harness.release_calls == 1
    assert pending not in harness._pending_orders
    assert harness.ct_trader.flatten_calls == []


def test_periodic_pending_loop_keeps_unproven_entry_quarantined(monkeypatch):
    pending = _pending(_Strategy())
    pending["_unconfirmed_entry_quarantined"] = False
    harness = _LoopHarness(pending, released=False)
    _run_loop(monkeypatch, harness)
    assert harness.release_calls == 1
    assert pending in harness._pending_orders
    assert harness.quarantined_ids == [25410]


class _ClosedSession:
    def is_active(self):
        return False


def test_post_session_flat_path_resolves_natively_rejected_entry(monkeypatch):
    strategy = _Strategy()
    strategy.session = _ClosedSession()
    pending = _pending(strategy)
    harness = _LoopHarness(pending, released=True)
    _run_loop(monkeypatch, harness)
    assert harness.release_calls == 1
    assert pending not in harness._pending_orders
    assert harness.ct_trader.flatten_calls == []


def test_fresh_unlinked_fill_on_continuous_intent_stays_pending_until_settlement():
    """Prod 2026-10-08 18:34: once ZF.v.0 intents resolved, a healthy fresh fill
    (not yet linked by the fill reconciler) was written Sent -> Uncertain
    (native_fill_missing_durable_correlation). Before settlement it must stay
    pending so the fill reconciler and executor book it normally."""
    source = _intent(contract="ZF.v.0")
    fill = finality._as_evidence({
        "id": 50670, "account": ACCOUNT, "contract": "ZF DEC26", "side": "Short", "quantity": 1,
        "occurred_at": CREATED + timedelta(seconds=2), "reason": None,
        "decision_fingerprint": None, "native_order_id": "fresh-fill-order",
    }, "fill")
    assert finality._tuple_matches(source, fill)
    early = finality.finality_for_intent(source, [fill], now=CREATED + timedelta(seconds=60))
    assert (early.state, early.status) == ("pending", None)
    late = finality.finality_for_intent(source, [fill], now=CREATED + timedelta(minutes=10))
    assert (late.state, late.reason) == ("uncertain", "native_fill_missing_durable_correlation")
