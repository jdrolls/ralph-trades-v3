"""#2200 part (b): product entitlement resolution, reject learning, and the
copier-coverage reconciler's entitlement findings.

Pure tests always run. The learner's real SQL (upsert ON CONFLICT against the
migration's own DDL) runs only with RALPH_TEST_PG=docker.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pp = _load("_t2200_product_permissions", ROOT / "scripts" / "product_permissions.py")
rec = _load("_t2200_copier_reconcile", ROOT / "scripts" / "copier_coverage_reconcile.py")

RMS = "Rejected at RMS - Product code not permissioned (ZB)"
PERMS = pp.ProductPermissions(True, (
    pp.ProductPermission("bulenox", None, "ZB", False, "observed_reject"),
    pp.ProductPermission("bulenox", "BX-Entitled", "ZB", True, "operator"),
    pp.ProductPermission("apex", None, "CL", True, "observed_fill"),
))


def test_product_root_matches_sql_split():
    assert pp.product_root("ZB.v.0") == "ZB"
    assert pp.product_root(" mnq.v.0 ") == "MNQ"
    assert pp.product_root("ES") == "ES"


@pytest.mark.parametrize("text,firm,expected", [
    (RMS, "bulenox", "ZB"),
    ("Order (ES) rejected: Product code not permissioned (ZB)", "bulenox", "ZB"),
    ("Order (ES) rejected: Product code not permissioned", "bulenox", None),
    ("rejected at rms - product code NOT PERMISSIONED ( ub )", None, "UB"),
    (RMS, "tradeify", "ZB"),
    ("Liquidation only contract is about to be expired", "apex", None),
    ("Product code not permissioned", "bulenox", None),  # no root named -> never guess
    ("", "bulenox", None),
    (None, None, None),
])
def test_parse_product_not_permissioned(text, firm, expected):
    assert pp.parse_product_not_permissioned(text, firm) == expected


def test_resolution_order_account_then_firm_then_unknown():
    deny = pp.resolve_permission(PERMS, "Bulenox", "BX-M103090050562", "ZB")
    assert (deny.permitted, deny.scope, deny.denied) == (False, "firm", True)
    override = pp.resolve_permission(PERMS, "bulenox", " bx-entitled ", "zb")
    assert (override.permitted, override.scope) == (True, "account")
    assert pp.resolve_permission(PERMS, "bulenox", "BX-1", "CL").scope == "unknown"
    assert not pp.resolve_permission(PERMS, "bulenox", "BX-1", "CL").denied
    assert pp.resolve_permission(PERMS, "apex", "APEX-1", "CL").permitted is True


def test_resolution_follows_sql_order_including_1324_ban():
    perms = pp.ProductPermissions(True, (
        pp.ProductPermission("tradeify", None, "ZN", True, "observed_fill"),
        pp.ProductPermission("tradeify", "TDFY-OK", "ZN", True, "operator"),
    ))
    ban = {("Tradeify", "zn")}
    banned = pp.resolve_permission(perms, "tradeify", "TDFY-1", "ZN", ban)
    assert (banned.permitted, banned.scope) == (False, "firm_instrument_policy")
    assert pp.resolve_permission(perms, "tradeify", "TDFY-OK", "ZN", ban).permitted is True
    assert pp.resolve_permission(perms, "tradeify", "TDFY-1", "ZN").permitted is True


def test_reconcile_does_not_double_page_a_1324_ban():
    perms = pp.ProductPermissions(True, (pp.ProductPermission("tradeify", None, "ZN", True, "observed_fill"),))
    policy = [rec.FirmInstrumentPolicy("tradeify", "ZN", "disallowed")]
    result = rec._gate_evaluation(
        "SimCT-Tradeify-1", "ZN.v.0", [], [_tab("SimCT-Tradeify-1", "ZN DEC26", "TDFY-1")], policy,
        "ZN DEC26", follower="TDFY-1", firm="tradeify", product_permissions=perms,
    )
    assert _codes(result)[0] == ["firm_disallowed"]


def test_reconcile_suppresses_firm_deny_row_under_a_1324_ban():
    perms = pp.ProductPermissions(True, (pp.ProductPermission("tradeify", None, "ZN", False, "observed_reject"),))
    policy = [rec.FirmInstrumentPolicy("tradeify", "ZN", "disallowed")]
    tab = _tab("SimCT-Tradeify-1", "ZN DEC26", "TDFY-1")
    gate = rec._gate_evaluation(
        "SimCT-Tradeify-1", "ZN.v.0", [], [tab], policy, "ZN DEC26",
        follower="TDFY-1", firm="tradeify", product_permissions=perms,
    )
    assert _codes(gate)[0] == ["firm_disallowed"]
    seat = rec.Seat("560", "SimCT-Tradeify-1", "ZN.v.0", "9", "TDFY-1", "tradeify",
                    "funded", None, "live", "execution_verified", True)
    hourly = rec.evaluate([seat], [tab], policy, {}, {("SimCT-Tradeify-1", "ZN"): "ZN DEC26"},
                          product_permissions=perms)
    assert _codes(hourly)[0] == ["firm_disallowed"]


def _tab(master="SimCT-Bulenox-2", instrument="ZB DEC26", follower="BX-M103090050562"):
    return rec.CopierTab(master, instrument, (rec.CopierFollower(follower, True),))


def _codes(evaluation):
    return [f.code for f in evaluation.critical], [f.code for f in evaluation.warning]


def test_gate_blocks_not_permissioned_follower():
    result = rec._gate_evaluation(
        "SimCT-Bulenox-2", "ZB.v.0", [], [_tab()], [], "ZB DEC26",
        follower="BX-M103090050562", firm="bulenox", product_permissions=PERMS,
    )
    critical, _ = _codes(result)
    assert critical == ["product_not_permissioned"]
    assert "scope=firm source=observed_reject" in result.critical[0].detail


def test_gate_allows_override_and_unknown_and_is_backward_compatible():
    for follower, perms in (("BX-Entitled", PERMS), ("BX-M103090050562", None),
                            ("BX-M103090050562", pp.ProductPermissions(True, ()))):
        result = rec._gate_evaluation(
            "SimCT-Bulenox-2", "ZB.v.0", [], [_tab(follower=follower)], [], "ZB DEC26",
            follower=follower, firm="bulenox", product_permissions=perms,
        )
        assert result.critical == (), (follower, perms, result.critical)


def test_gate_fails_closed_when_permissions_unreadable():
    result = rec._gate_evaluation(
        "SimCT-Bulenox-2", "ZB.v.0", [], [_tab()], [], "ZB DEC26",
        follower="BX-M103090050562", firm="bulenox",
        product_permissions=pp.ProductPermissions(False, (), "table missing"),
    )
    assert _codes(result)[0] == ["product_permissions_unavailable"]


def _seat(follower="BX-M103090050562"):
    return rec.Seat("1336", "SimCT-Bulenox-2", "ZB.v.0", "77", follower, "bulenox",
                    "funded", None, "live", "execution_verified", True)


def test_hourly_evaluate_flags_enabled_seat_and_warns_when_unavailable():
    contracts = {("SimCT-Bulenox-2", "ZB"): "ZB DEC26"}
    result = rec.evaluate([_seat()], [_tab()], [], {}, contracts, product_permissions=PERMS)
    critical, _ = _codes(result)
    assert critical == ["product_not_permissioned"]
    assert "live_strategy_id=1336" in result.critical[0].detail
    clean = rec.evaluate([_seat("BX-Entitled")], [_tab(follower="BX-Entitled")], [], {}, contracts,
                         product_permissions=PERMS)
    assert clean.critical == ()
    unavailable = rec.evaluate([_seat()], [_tab()], [], {}, contracts,
                               product_permissions=pp.ProductPermissions(False, (), "missing"))
    assert _codes(unavailable) == ([], ["product_permissions_unavailable"])
    assert rec.evaluate([_seat()], [_tab()], [], {}, contracts).critical == ()


# ── learner SQL against the migration's own DDL (docker only) ────────────────

def _migration_ddl() -> list[str]:
    sql = (ROOT / "scripts" / "migrate_2026-10-18_2200_permitted_products.sql").read_text()
    table = re.search(r"CREATE TABLE IF NOT EXISTS firm_permitted_products \(.*?\n\);", sql, re.S)
    indexes = re.findall(r"CREATE UNIQUE INDEX IF NOT EXISTS uq_firm_permitted_products_\w+.*?;", sql, re.S)
    assert table and len(indexes) == 2
    return [table.group(0), *indexes]


@pytest.fixture
def db():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    sqlalchemy = pytest.importorskip("sqlalchemy")
    url = "postgresql://{u}:{p}@{h}:{port}/{d}".format(
        u=os.environ["POSTGRES_USER"], p=os.environ["POSTGRES_PASSWORD"],
        h=os.environ["POSTGRES_HOST"], port=os.environ["POSTGRES_PORT"], d=os.environ["POSTGRES_DB"])
    engine = sqlalchemy.create_engine(url)
    schema = "t2200_" + uuid.uuid4().hex
    text = sqlalchemy.text
    with engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.execute(text(f'SET search_path TO "{schema}"'))
        conn.execute(text("""
            CREATE TABLE nt_order_events (id bigserial PRIMARY KEY, account text NOT NULL,
                instrument text NOT NULL, order_state text NOT NULL, native_reason text,
                nt_time timestamptz NOT NULL);
            CREATE TABLE prop_farm_accounts (id serial PRIMARY KEY, firm text NOT NULL,
                account_name text, sim_account_id integer, status text);
            CREATE TABLE winners (id integer PRIMARY KEY, instrument_id text);
            CREATE TABLE live_strategies (id integer PRIMARY KEY, winner_id integer,
                sim_account_id integer, is_enabled boolean, role text);
        """))
        for statement in _migration_ddl():
            conn.execute(text(statement))
        try:
            yield conn
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.commit()
    engine.dispose()


def test_learner_records_account_denial_once_and_respects_newer_evidence(db):
    from sqlalchemy import text
    now = datetime.now(timezone.utc)
    db.execute(text("""
        INSERT INTO prop_farm_accounts(firm, account_name, sim_account_id, status)
             VALUES ('Bulenox', 'BX-M103090050562', 34, 'funded'), ('apex', 'APEX-1', 35, 'funded');
        INSERT INTO winners VALUES (1, 'ZB.v.0'), (2, 'ES.v.0');
        INSERT INTO live_strategies VALUES (1336, 1, 34, true, 'live'), (1400, 2, 34, true, 'live');
    """))
    db.execute(text("""
        INSERT INTO nt_order_events(account, instrument, order_state, native_reason, nt_time) VALUES
          ('BX-M103090050562', 'ZB DEC26', 'Rejected', :rms, :t1),
          ('BX-M103090050562', 'ZB DEC26', 'Rejected', :rms, :t2),
          ('APEX-1', 'CL DEC26', 'Rejected', 'Liquidation only contract is about to be expired', :t2)
    """), {"rms": RMS, "t1": now - timedelta(hours=2), "t2": now - timedelta(hours=1)})

    dry = pp.learn_from_rejects(db, 72, dry_run=True)
    assert [(d.account_name, d.product_root, d.newly_denied) for d in dry] == [("BX-M103090050562", "ZB", False)]
    assert db.execute(text("SELECT count(*) FROM firm_permitted_products")).scalar() == 0

    learned = pp.learn_from_rejects(db, 72, dry_run=False)
    assert [(d.firm, d.product_root, d.newly_denied, d.strategies) for d in learned] == [
        ("bulenox", "ZB", True, ("1336",))]
    row = db.execute(text("SELECT firm, account_name, permitted, source, observed_at FROM firm_permitted_products")).one()
    assert (row.firm, row.account_name, row.permitted, row.source) == ("bulenox", "BX-M103090050562", False, "observed_reject")

    again = pp.learn_from_rejects(db, 72, dry_run=False)
    assert all(not d.newly_denied for d in again), "a known denial must not page again"

    # A newer reject on an already-denied row refreshes observed_at/evidence without paging.
    before = db.execute(text("SELECT observed_at FROM firm_permitted_products")).scalar()
    db.execute(text("INSERT INTO nt_order_events(account, instrument, order_state, native_reason, nt_time) "
                    "VALUES ('BX-M103090050562', 'ZB DEC26', 'Rejected', :rms, :t3)"),
               {"rms": RMS, "t3": now - timedelta(minutes=30)})
    refreshed = pp.learn_from_rejects(db, 72, dry_run=False)
    assert all(not d.newly_denied for d in refreshed)
    row = db.execute(text("SELECT permitted, observed_at, evidence->>'nt_order_event_id' AS ev "
                          "FROM firm_permitted_products")).one()
    newest = db.execute(text("SELECT max(id) FROM nt_order_events")).scalar()
    assert row.permitted is False and row.observed_at > before and row.ev == str(newest)

    # A newer operator permit is not overridden by older rejects ...
    db.execute(text("UPDATE firm_permitted_products SET permitted=true, source='operator', observed_at=now()"))
    assert all(not d.newly_denied for d in pp.learn_from_rejects(db, 72, dry_run=False))
    assert db.execute(text("SELECT permitted FROM firm_permitted_products")).scalar() is True
    # ... but a reject observed after the permit flips it back and pages.
    db.execute(text("INSERT INTO nt_order_events(account, instrument, order_state, native_reason, nt_time) "
                    "VALUES ('BX-M103090050562', 'ZB DEC26', 'Rejected', :rms, now() + interval '1 minute')"),
               {"rms": RMS})
    assert any(d.newly_denied for d in pp.learn_from_rejects(db, 72, dry_run=False))
    assert db.execute(text("SELECT permitted FROM firm_permitted_products")).scalar() is False

    loaded = pp.load_product_permissions(db)
    assert loaded.available and pp.resolve_permission(loaded, "bulenox", "BX-M103090050562", "ZB").denied


def test_learner_skips_instrument_mismatch_blown_and_ambiguous_accounts(db):
    from sqlalchemy import text
    db.execute(text("""
        INSERT INTO prop_farm_accounts(firm, account_name, sim_account_id, status) VALUES
          ('bulenox', 'BX-1', 1, 'funded'),
          ('bulenox', 'BX-DEAD', 2, 'blown'),
          ('bulenox', 'SHARED-1', 3, 'funded'), ('goat', 'SHARED-1', 4, 'funded');
        INSERT INTO nt_order_events(account, instrument, order_state, native_reason, nt_time) VALUES
          ('BX-1', 'ES DEC26', 'Rejected', 'Order (ES) rejected: Product code not permissioned (ZB)', now()),
          ('BX-DEAD', 'ZB DEC26', 'Rejected', :rms, now()),
          ('SHARED-1', 'ZB DEC26', 'Rejected', :rms, now());
    """), {"rms": RMS})
    assert pp.learn_from_rejects(db, 72, dry_run=False) == []
    assert db.execute(text("SELECT count(*) FROM firm_permitted_products")).scalar() == 0
    db.execute(text("INSERT INTO nt_order_events(account, instrument, order_state, native_reason, nt_time) "
                    "VALUES ('BX-1', 'ZB DEC26', 'Rejected', 'Order (ES) rejected: Product code not permissioned (ZB)', now())"))
    learned = pp.learn_from_rejects(db, 72, dry_run=False)
    assert [(d.account_name, d.product_root, d.newly_denied) for d in learned] == [("BX-1", "ZB", True)]
