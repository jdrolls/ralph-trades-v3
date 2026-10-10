"""#2069: retained RTY rejection and unbooked native entry for strategy 321.

Production rows (ralph-live, read 2026-10-09), SimRalph-24 / RTY.v.0 / Sell qty 1:

* live_orders 20976 (2026-09-10) stayed ``Uncertain``
  (``settlement_expired_without_native_finality``) although native order
  036d7a87... was Initialized/Submitted inside its dispatch interval and
  ``Rejected`` at 12:00:28.723318Z. Finality marked it Uncertain at settlement,
  before the #2113 linker existed; the linker only examines intents inside its
  72h lookback, so the row could never be linked again.
* live_orders 23834 (2026-09-25) stayed ``Sent``. Its shadow-ledger transport
  attempt row was never written, and #1660 finality only selected intents with
  an accepted attempt, so the source order was invisible to settlement even
  though native execution 47376 (Short 1 @ 2866.5, RTY DEC26) was exactly
  linked to it by the fill reconciler.
* The executor's reconcile flatten of that unbooked short (execution 47377,
  BuyToCover "Close" 12:24:12Z) was labelled ``pre_session_test`` purely by
  time of day although Ralph had dispatched 23834 on the same seat 85s earlier.
"""
from __future__ import annotations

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


finality = _load("_t2069_finality", "services/nt-webhook/finality.py")
reconciler = _load("_t2069_reconciler", "services/nt-webhook/reconciler.py")

UTC = timezone.utc
ACCOUNT = "SimRalph-24"
STRATEGY_ID = 321
NOW = datetime(2026, 10, 9, 3, 13, 56, tzinfo=UTC)

# live_orders 20976 / execution_intents b6a3e53f-...
REJ_ORDER = 20976
REJ_CREATED = datetime(2026, 9, 10, 12, 0, 1, 560835, tzinfo=UTC)
REJ_ACCEPTED = datetime(2026, 9, 10, 12, 0, 8, 815688, tzinfo=UTC)
REJ_LIVE_CREATED = datetime(2026, 9, 10, 12, 0, 8, 837219)
REJ_NATIVE = "036d7a8746274e96bfc084cca6568ed9"
REJ_LIFECYCLE = [
    ("Initialized", datetime(2026, 9, 10, 12, 0, 8, 464284, tzinfo=UTC)),
    ("Submitted", datetime(2026, 9, 10, 12, 0, 8, 595940, tzinfo=UTC)),
    ("Rejected", datetime(2026, 9, 10, 12, 0, 28, 723318, tzinfo=UTC)),
]

# live_orders 23834 / execution_intents c90e3f69-... (no transport attempt row)
ENTRY_ORDER = 23834
ENTRY_CREATED = datetime(2026, 9, 25, 12, 22, 46, 353238, tzinfo=UTC)
ENTRY_LIVE_CREATED = datetime(2026, 9, 25, 12, 22, 47, 112334)
ENTRY_NATIVE = "8e68a4f4dded4cf08aa2641e77abc9b3"
ENTRY_FILL_TIME = datetime(2026, 9, 25, 12, 22, 48, 100820, tzinfo=UTC)
EXIT_NATIVE = "52008e18144c45788d84bdc74c137e5f"
EXIT_FILL_TIME = datetime(2026, 9, 25, 12, 24, 12, 609419, tzinfo=UTC)
PRIOR_STOP_NATIVE = "35823fd075084542b27e33078a4eda57"
PRIOR_STOP_FILL_TIME = datetime(2026, 9, 25, 12, 22, 40, 66968, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Pure finality decisions on the real row shapes
# ---------------------------------------------------------------------------


def _entry_intent(**changes):
    values = dict(
        id="c90e3f69-604e-4610-b87d-ae970070f9a8", live_order_id=ENTRY_ORDER,
        account=ACCOUNT, contract="RTY.v.0", action="Sell", quantity=1,
        created_at=ENTRY_CREATED, status="Sent", enabled_alert_seat=True,
    )
    values.update(changes)
    return finality.Intent(**values)


def _fill(execution_id, side, when, native):
    return finality.Evidence(
        id=f"fill:{execution_id}", kind="fill", account=ACCOUNT, contract="RTY DEC26",
        side=side, quantity=1, occurred_at=when, native_order_id=native,
    )


ENTRY_WINDOW_FILLS = [
    _fill("nt:11:SimRalph-24:b2d1", "Long", PRIOR_STOP_FILL_TIME, PRIOR_STOP_NATIVE),
    _fill("nt:11:SimRalph-24:8e1e", "Short", ENTRY_FILL_TIME, ENTRY_NATIVE),
    _fill("nt:11:SimRalph-24:17f3", "Long", EXIT_FILL_TIME, EXIT_NATIVE),
]


def test_post_previous_close_entry_does_not_remain_sent_after_settlement():
    outcome = finality.finality_for_intent(
        _entry_intent(), ENTRY_WINDOW_FILLS, now=NOW,
    )
    # The exact entry fill is tuple evidence only (no durable link on the
    # intent): it can never fabricate Filled, but it must not leave Sent.
    assert (outcome.state, outcome.status) == ("uncertain", "Uncertain")
    assert outcome.reason == "native_fill_missing_durable_correlation"
    # Only the Short entry fill is admitted; the prior stop and the later
    # BuyToCover flatten are exit vocabulary for a Sell entry.
    assert outcome.evidence_ids == ("fill:nt:11:SimRalph-24:8e1e",)
    assert outcome.alert


def test_post_previous_close_entry_stays_pending_inside_settlement():
    outcome = finality.finality_for_intent(
        _entry_intent(), ENTRY_WINDOW_FILLS, now=ENTRY_CREATED + timedelta(seconds=60),
    )
    assert outcome.state == "pending" and outcome.status is None


def test_entry_with_durable_native_link_is_filled_at_native_time():
    outcome = finality.finality_for_intent(
        _entry_intent(native_order_id=ENTRY_NATIVE), ENTRY_WINDOW_FILLS, now=NOW,
    )
    assert (outcome.state, outcome.status) == ("filled", "Filled")
    assert outcome.filled_at == ENTRY_FILL_TIME


def test_rty_continuous_intent_resolves_to_the_traded_contracts():
    assert finality.intent_resolved_contract("RTY.v.0", REJ_CREATED) == "RTY 2026-09"
    assert finality.intent_resolved_contract("RTY.v.0", ENTRY_CREATED) == "RTY 2026-12"


# ---------------------------------------------------------------------------
# PostgreSQL integration (RALPH_TEST_PG=docker)
# ---------------------------------------------------------------------------


_PG_DSN: dict = {}


@pytest.fixture
def pg():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import psycopg2

    schema = "t2069_" + uuid.uuid4().hex
    params = dict(
        dbname=os.environ["POSTGRES_DB"], user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    conn = psycopg2.connect(**params)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute("""
                CREATE TABLE sim_accounts (
                    id integer PRIMARY KEY, name text NOT NULL, broker_account_name text,
                    role text
                );
                CREATE TABLE live_strategies (
                    id integer PRIMARY KEY, sim_account_id integer NOT NULL,
                    is_enabled boolean NOT NULL DEFAULT TRUE, role text NOT NULL DEFAULT 'live'
                );
                CREATE TABLE live_orders (
                    id integer PRIMARY KEY, created_at timestamp without time zone NOT NULL,
                    live_strategy_id integer NOT NULL, contract_symbol text NOT NULL,
                    action text NOT NULL, quantity integer NOT NULL, effective_account text,
                    status text NOT NULL, signal_reason text, decision_fingerprint text,
                    error_message text, filled_at timestamp without time zone
                );
                CREATE TABLE live_positions (
                    id integer PRIMARY KEY, live_strategy_id integer NOT NULL, effective_account text,
                    contract_symbol text NOT NULL, opened_at timestamp without time zone NOT NULL,
                    closed_at timestamp without time zone, quantity integer NOT NULL, avg_entry_price numeric,
                    stop_order_id text, take_profit_order_id text
                );
                CREATE TABLE execution_intents (
                    id uuid PRIMARY KEY, live_order_id integer NOT NULL UNIQUE,
                    source_account text NOT NULL, canonical_contract text NOT NULL,
                    requested_action text NOT NULL, requested_quantity integer NOT NULL,
                    created_at timestamptz NOT NULL,
                    finality_state text NOT NULL DEFAULT 'pending', finality_reason text,
                    finalized_at timestamptz, native_order_id text
                );
                CREATE TABLE execution_transport_attempts (
                    id bigserial PRIMARY KEY, execution_intent_id uuid NOT NULL,
                    transport_state text NOT NULL, transport_accepted_at timestamptz
                );
                CREATE TABLE execution_finality_events (
                    id bigserial PRIMARY KEY, execution_intent_id uuid NOT NULL,
                    finality_state text NOT NULL, native_reason text, evidence_ids jsonb,
                    evidence_fingerprint text NOT NULL,
                    created_at timestamptz NOT NULL DEFAULT NOW(),
                    UNIQUE (execution_intent_id, evidence_fingerprint)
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
                    nt_time timestamptz NOT NULL, native_reason text, decision_fingerprint text
                );
                INSERT INTO sim_accounts VALUES (24, 'SimRalph-24', 'SimRalph-24', 'bench');
                INSERT INTO live_strategies VALUES (321, 24, TRUE, 'live');
            """)
        conn.autocommit = False
        _PG_DSN.clear()
        _PG_DSN.update(params, options=f"-csearch_path={schema}")
        yield conn
    finally:
        conn.rollback()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()


def _seed_order(pg, *, order_id, live_created, intent_created, status, finality_state,
                attempt=None, signal="entry_short", native_order_id=None, intent_id=None):
    intent_id = intent_id or str(uuid.uuid4())
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders (id, created_at, live_strategy_id, contract_symbol, action, "
            "quantity, effective_account, status, signal_reason, error_message) "
            "VALUES (%s,%s,%s,'RTY.v.0','Sell',1,%s,%s,%s,%s)",
            (order_id, live_created, STRATEGY_ID, ACCOUNT, status, signal,
             "settlement_expired_without_native_finality" if status == "Uncertain" else None),
        )
        cur.execute(
            "INSERT INTO execution_intents (id, live_order_id, source_account, canonical_contract, "
            "requested_action, requested_quantity, created_at, finality_state, native_order_id) "
            "VALUES (%s::uuid,%s,%s,'RTY.v.0','Sell',1,%s,%s,%s)",
            (intent_id, order_id, ACCOUNT, intent_created, finality_state, native_order_id),
        )
        if attempt is not None:
            state, accepted_at = attempt
            cur.execute(
                "INSERT INTO execution_transport_attempts "
                "(execution_intent_id, transport_state, transport_accepted_at) VALUES (%s::uuid,%s,%s)",
                (intent_id, state, accepted_at),
            )
    pg.commit()
    return intent_id


def _seed_rejection_lifecycle(pg, *, native=REJ_NATIVE, shift=timedelta(0)):
    with pg.cursor() as cur:
        for state, when in REJ_LIFECYCLE:
            cur.execute(
                "INSERT INTO nt_order_events (order_id, account, instrument, order_type, order_action, "
                "order_state, oco_id, quantity, nt_time) "
                "VALUES (%s,%s,'RTY SEP26','Market','Sell',%s,'',1,%s)",
                (native, ACCOUNT, state, when + shift),
            )
    pg.commit()


def _seed_rejected_20976(pg, **changes):
    values = dict(
        order_id=REJ_ORDER, live_created=REJ_LIVE_CREATED, intent_created=REJ_CREATED,
        status="Uncertain", finality_state="uncertain", attempt=("accepted", REJ_ACCEPTED),
    )
    values.update(changes)
    intent_id = _seed_order(pg, **values)
    _seed_rejection_lifecycle(pg)
    return intent_id


def _seed_entry_23834(pg, *, attempt=None):
    intent_id = _seed_order(
        pg, order_id=ENTRY_ORDER, live_created=ENTRY_LIVE_CREATED, intent_created=ENTRY_CREATED,
        status="Sent", finality_state="pending", attempt=attempt,
    )
    with pg.cursor() as cur:
        for execution_id, native, side, price, when, matched in (
            ("nt:11:SimRalph-24:b2d1fc2d", PRIOR_STOP_NATIVE, "Long", 2866.5, PRIOR_STOP_FILL_TIME, None),
            ("nt:11:SimRalph-24:8e1e5c97", ENTRY_NATIVE, "Short", 2866.5, ENTRY_FILL_TIME, ENTRY_ORDER),
            ("nt:11:SimRalph-24:17f3fcd0", EXIT_NATIVE, "Long", 2866.8, EXIT_FILL_TIME, None),
        ):
            cur.execute(
                "INSERT INTO nt_executions (execution_id, order_id, account, instrument, side, price, "
                "quantity, nt_time, matched_order_id) VALUES (%s,%s,%s,'RTY DEC26',%s,%s,1,%s,%s)",
                (execution_id, native, ACCOUNT, side, price, when, matched),
            )
    pg.commit()
    return intent_id


def _link(pg, now=NOW):
    import psycopg2.extras

    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        stats = reconciler.link_native_entry_rejections(cur, now=now)
    pg.commit()
    return stats


def _run_finality(pg, monkeypatch, now=NOW):
    import psycopg2.extensions

    sent = []
    monkeypatch.setattr(finality, "DB_DSN", psycopg2.extensions.make_dsn(**_PG_DSN))
    monkeypatch.setattr(finality, "notify", lambda *args, **kwargs: sent.append(args))
    stats = finality.reconcile_entry_finality(now=now)
    return stats, sent


def _row(pg, order_id):
    with pg.cursor() as cur:
        cur.execute(
            "SELECT lo.status, lo.error_message, lo.filled_at, ei.finality_state, ei.native_order_id "
            "FROM live_orders lo JOIN execution_intents ei ON ei.live_order_id = lo.id WHERE lo.id = %s",
            (order_id,),
        )
        return cur.fetchone()


def test_pg_native_rejection_remaining_uncertain_past_lookback_becomes_rejected(pg, monkeypatch):
    """Regression: Uncertain row + definitive native Rejected → terminal Rejected."""
    _seed_rejected_20976(pg)
    stats = _link(pg)
    assert stats["linked"] == 1, stats
    assert _row(pg, REJ_ORDER)[4] == REJ_NATIVE
    _run_finality(pg, monkeypatch)
    status, reason, filled_at, finality_state, native = _row(pg, REJ_ORDER)
    assert (status, finality_state) == ("Rejected", "rejected")
    assert reason == "native_order_rejected" and filled_at is None
    # Idempotent second pass.
    assert _link(pg)["linked"] == 0
    _run_finality(pg, monkeypatch)
    assert _row(pg, REJ_ORDER)[:4] == ("Rejected", "native_order_rejected", None, "rejected")


def test_pg_historical_lane_never_admits_sent_or_pending_rows(pg):
    _seed_rejected_20976(pg, status="Sent", finality_state="pending")
    stats = _link(pg)
    assert stats["examined"] == 0
    assert _row(pg, REJ_ORDER)[4] is None


def test_pg_historical_lane_keeps_every_identity_guard(pg):
    # An open RTY position on the seat across the dispatch interval blocks the link.
    _seed_rejected_20976(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_positions VALUES (1, %s, %s, 'RTY', %s, NULL, -1, NULL, NULL)",
            (STRATEGY_ID, ACCOUNT, datetime(2026, 9, 10, 11, 0)),
        )
    pg.commit()
    stats = _link(pg)
    assert stats["examined"] == 1 and stats["refused"] == 1 and stats["linked"] == 0
    assert _row(pg, REJ_ORDER)[4] is None


def test_pg_historical_lane_is_separately_bounded_and_cannot_starve_recent(pg, monkeypatch):
    monkeypatch.setattr(reconciler, "NATIVE_REJECTION_LINK_HISTORICAL_BATCH_SIZE", 1)
    monkeypatch.setattr(reconciler, "NATIVE_REJECTION_LINK_BATCH_SIZE", 1)
    for offset, order_id in ((0, 1), (1, 2)):
        created = REJ_CREATED + timedelta(days=offset)
        _seed_order(
            pg, order_id=order_id, live_created=created.replace(tzinfo=None),
            intent_created=created, status="Uncertain", finality_state="uncertain",
            attempt=("accepted", created + timedelta(seconds=7)),
        )
    recent = NOW - timedelta(hours=1)
    _seed_order(
        pg, order_id=3, live_created=recent.replace(tzinfo=None), intent_created=recent,
        status="Uncertain", finality_state="uncertain",
        attempt=("accepted", recent + timedelta(seconds=7)),
    )
    assert _link(pg)["examined"] == 2  # one recent + one historical


def test_pg_entry_without_transport_attempt_no_longer_remains_sent(pg, monkeypatch):
    """Regression: post-previous-close Sent entry with an exact native fill."""
    _seed_entry_23834(pg)
    stats, sent = _run_finality(pg, monkeypatch)
    assert stats["uncertain"] == 1, stats
    status, reason, filled_at, finality_state, native = _row(pg, ENTRY_ORDER)
    assert (status, finality_state) == ("Uncertain", "uncertain")
    assert reason == "native_fill_missing_durable_correlation"
    # Never fabricated: no fill time, no native identity, nothing booked.
    assert filled_at is None and native is None
    assert len(sent) == 1


def test_pg_entry_without_transport_attempt_is_untouched_inside_settlement(pg, monkeypatch):
    _seed_entry_23834(pg)
    stats, _ = _run_finality(pg, monkeypatch, now=ENTRY_CREATED + timedelta(seconds=90))
    assert stats["uncertain"] == 0
    assert _row(pg, ENTRY_ORDER)[:4] == ("Sent", None, None, "pending")


def test_pg_entry_with_only_non_accepted_attempt_is_unchanged(pg, monkeypatch):
    _seed_entry_23834(pg, attempt=("unknown", None))
    _run_finality(pg, monkeypatch)
    assert _row(pg, ENTRY_ORDER)[:4] == ("Sent", None, None, "pending")


# ---------------------------------------------------------------------------
# Unmatched-fill classification
# ---------------------------------------------------------------------------


def _exit_47377():
    return {
        "id": 47377, "order_id": EXIT_NATIVE, "account": ACCOUNT, "instrument": "RTY DEC26",
        "side": "Long", "price": 2866.8, "quantity": 1, "nt_time": EXIT_FILL_TIME,
    }


def _classify(pg, row):
    import psycopg2.extras

    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        return reconciler.classify_unmatched_fill(cur, row)


def test_pg_reconcile_flatten_after_ralph_entry_is_not_a_pre_session_test(pg):
    _seed_entry_23834(pg)
    assert _classify(pg, _exit_47377()) == "orphan"


def test_pg_pre_session_fill_without_ralph_source_order_stays_test(pg):
    assert _classify(pg, _exit_47377()) == "pre_session_test"


def test_pg_source_order_on_other_root_or_account_or_older_keeps_test_label(pg):
    with pg.cursor() as cur:
        for order_id, symbol, account, created in (
            (1, "ES.v.0", ACCOUNT, ENTRY_LIVE_CREATED),
            (2, "RTY.v.0", "SimRalph-25", ENTRY_LIVE_CREATED),
            (3, "RTY.v.0", ACCOUNT, ENTRY_LIVE_CREATED - timedelta(minutes=40)),
            (4, "RTY.v.0", ACCOUNT, (EXIT_FILL_TIME + timedelta(seconds=5)).replace(tzinfo=None)),
        ):
            cur.execute(
                "INSERT INTO live_orders (id, created_at, live_strategy_id, contract_symbol, action, "
                "quantity, effective_account, status) VALUES (%s,%s,%s,%s,'Sell',1,%s,'Filled')",
                (order_id, created, STRATEGY_ID, symbol, account),
            )
    pg.commit()
    assert _classify(pg, _exit_47377()) == "pre_session_test"


def test_pg_in_session_classification_is_unchanged(pg):
    _seed_entry_23834(pg)
    row = {**_exit_47377(), "nt_time": EXIT_FILL_TIME.replace(hour=15)}
    assert _classify(pg, row) == "possibly_external"
    assert _classify(pg, {**row, "order_id": None}) == "orphan"


def test_pg_historical_lane_refuses_prod_shape_with_enabled_si_cotenant(pg):
    # Production: SimRalph-24 also carries enabled strategy 1105 (SI.v.0). The
    # #1646 seat-exclusivity guard is account-wide, so the automated linker
    # must refuse 20976; it is resolved only by the attended #2069 repair.
    with pg.cursor() as cur:
        cur.execute("INSERT INTO live_strategies VALUES (1105, 24, TRUE, 'live')")
    pg.commit()
    _seed_rejected_20976(pg)
    stats = _link(pg)
    assert stats["examined"] == 1 and stats["refused"] == 1 and stats["linked"] == 0
    assert _row(pg, REJ_ORDER)[:4] == (
        "Uncertain", "settlement_expired_without_native_finality", None, "uncertain",
    )
