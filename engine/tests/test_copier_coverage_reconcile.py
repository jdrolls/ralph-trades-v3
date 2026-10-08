"""Pure regression coverage for the Apex Copier coverage gate (#1380)."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "copier_coverage_reconcile.py"
SPEC = importlib.util.spec_from_file_location("_copier_coverage_reconcile_under_test", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

CopierFollower = MODULE.CopierFollower
CopierTab = MODULE.CopierTab
FirmInstrumentPolicy = MODULE.FirmInstrumentPolicy
Seat = MODULE.Seat
CopierExclusion = MODULE.CopierExclusion
ExclusionEvidence = MODULE.ExclusionEvidence
build_desired_state = MODULE.build_desired_state
plan_copier_state = MODULE.plan_copier_state
evaluate = MODULE.evaluate
parse_copier_tabs = MODULE.parse_copier_tabs
gate_evaluation = MODULE._gate_evaluation
gate_route_payload = MODULE._gate_route_payload
load_db_state = MODULE.load_db_state
resolve_executor_contract = MODULE.resolve_executor_contract


def seat(
    *,
    master: str = "SimCT-Tradeify-2",
    instrument_id: str = "GC.v.0",
    follower: str = "TDFY-1",
    firm: str = "tradeify",
    status: str = "eval_passed",
    eval_start_date: object | None = "2026-07-01",
) -> object:
    return Seat("1", master, instrument_id, "33", follower, firm, status, eval_start_date)


def tab(
    *,
    master: str = "SimCT-Tradeify-2",
    instrument: str = "GC AUG26",
    followers: tuple[object, ...] = (CopierFollower("TDFY-1", True),),
) -> object:
    return CopierTab(master, instrument, followers)


def eligible_seat(**kwargs: object) -> object:
    values = {
        "master": "SimCT-Tradeify-2",
        "instrument_id": "GC.v.0",
        "follower": "TDFY-1",
        "firm": "tradeify",
        "status": "eval_passed",
        "eval_start_date": "2026-07-01",
        "role": "live",
        "execution_status": "execution_verified",
        "account_active": True,
    }
    values.update(kwargs)
    return Seat("1", pfa_id="33", **values)


def current_contracts(value: str = "GC AUG26") -> dict[tuple[str, str], str]:
    return {("SimCT-Tradeify-2", "GC"): value}


def executor_contracts(
    *,
    master: str = "SimCT-Tradeify-2",
    root: str = "GC",
    value: str = "GC AUG26",
) -> dict[tuple[str, str], str]:
    """Build the frozen forward-contract authority passed to ``evaluate``."""
    return {(master, root): value}


def exclusion_evidence(
    entries: tuple[object, ...] = (),
    *,
    source: str = "reviewed:1617",
    attested_at: datetime | None = None,
) -> object:
    return ExclusionEvidence(
        source,
        entries,
        attested_at=attested_at or datetime.now(timezone.utc),
    )


def codes(evaluation: object, severity: str) -> list[str]:
    return [finding.code for finding in getattr(evaluation, severity)]


def test_parse_copier_tabs_extracts_two_tabs_and_follower_states() -> None:
    xml = """<Workspace>
      <Tab-a><ApexCopierRootNode>
        <Account0><account>F1</account><onoff>True</onoff></Account0>
        <Account1><account>F2</account><onoff>false</onoff></Account1>
        <Controls><account>SimCT-One</account><instrument>MNQ SEP26</instrument></Controls>
      </ApexCopierRootNode></Tab-a>
      <Tab-b><ApexCopierRootNode>
        <Account0><account>F3</account><onoff>TRUE</onoff></Account0>
        <Controls><account>SimCT-Two</account><instrument>GC AUG26</instrument></Controls>
      </ApexCopierRootNode></Tab-b>
    </Workspace>"""

    tabs = parse_copier_tabs(xml)

    assert [(item.master, item.instrument) for item in tabs] == [
        ("SimCT-One", "MNQ SEP26"), ("SimCT-Two", "GC AUG26"),
    ]
    assert tabs[0].followers == (CopierFollower("F1", True), CopierFollower("F2", False))
    assert tabs[1].followers == (CopierFollower("F3", True),)


def test_apex_master_name_quirk_normalizes_before_matching() -> None:
    result = evaluate(
        [seat(master="SimCT-Apex-3", follower="APEX2573690000060", firm="apex")],
        [tab(master="SimCT-Apex3", followers=(CopierFollower("APEX2573690000060", True),))],
        [],
        {},
        executor_contracts(
            master="SimCT-Apex-3", root="GC", value="GC AUG26",
        ),
    )

    assert result.critical == ()
    assert result.warning == ()


def test_c1_reports_one_missing_tab() -> None:
    result = evaluate(
        [seat(instrument_id="MNQ.v.0")], [tab()], [], {},
        executor_contracts(root="MNQ", value="MNQ SEP26"),
    )

    assert codes(result, "critical") == ["no_copier_tab"]


@pytest.mark.parametrize("followers", [
    (CopierFollower("TDFY-1", False),),
    (CopierFollower("ANOTHER-FOLLOWER", True),),
])
def test_c2_reports_follower_off_or_absent(followers: tuple[object, ...]) -> None:
    result = evaluate(
        [seat()], [tab(followers=followers)], [], {}, executor_contracts(),
    )

    assert codes(result, "critical") == ["follower_off"]


def test_c3_is_independent_of_missing_tab() -> None:
    result = evaluate(
        [seat(instrument_id="ZN.v.0")],
        [tab()],
        [FirmInstrumentPolicy("tradeify", "ZN", "disallowed")],
        {},
        executor_contracts(root="ZN", value="ZN SEP26"),
    )

    assert codes(result, "critical") == ["no_copier_tab", "firm_disallowed"]


@pytest.mark.parametrize(
    "recent_contract",
    [
        "MGC 12-26",
        "MGC NOV26",
        "MGC 13-26",
        "MGC invalid",
    ],
)
def test_contract_month_drift_uses_forward_authority_not_historical_fill(
    recent_contract: str,
) -> None:
    result = evaluate(
        [seat(instrument_id="MGC.v.0")],
        [tab(instrument="MGC DEC26")],
        [],
        {("SimCT-Tradeify-2", "MGC"): recent_contract},
        executor_contracts(root="MGC", value="MGC DEC26"),
    )

    assert result.critical == ()
    assert "contract_month_drift" not in codes(result, "warning")


@pytest.mark.parametrize(
    "contract", [
        "MGC 00-26", "MGC 13-26", "MGC 1-226", "MGC 12--26", "MGC 12-2²",
        "MGC ²²-26", "MGC 12-26 EXTRA",
    ],
)
def test_invalid_observed_contracts_are_critical_against_forward_authority(
    contract: str,
) -> None:
    result = evaluate(
        [seat(instrument_id="MGC.v.0")],
        [tab(instrument=contract)],
        [],
        {("SimCT-Tradeify-2", "MGC"): contract},
        executor_contracts(root="MGC", value="MGC DEC26"),
    )

    assert "contract_month_drift" in codes(result, "critical")


def test_warning_checks_cover_contract_drift_missing_eval_date_and_orphan_tab() -> None:
    result = evaluate(
        [seat(status="eval", eval_start_date=None)],
        [
            tab(instrument="GC AUG26"),
            tab(
                master="SimCT-Bulenox-1",
                instrument="MYM SEP26",
                followers=(CopierFollower("BX-M103090070163", True),),
            ),
        ],
        [],
        {("SimCT-Tradeify-2", "GC"): "GC DEC26"},
        executor_contracts(root="GC", value="GC DEC26"),
    )

    assert codes(result, "critical") == ["contract_month_drift"]
    assert codes(result, "warning") == [
        "missing_eval_start_date", "orphan_armed_tab",
    ]


def test_contract_month_drift_ignores_newer_execution_for_an_unrelated_root() -> None:
    """Regression for #1880: a later GC fill cannot make a healthy MYM tab drift."""
    result = evaluate(
        [seat(instrument_id="MYM.v.0")],
        [tab(instrument="MYM SEP26")],
        [],
        {
            ("SimCT-Tradeify-2", "MYM"): "MYM SEP26",
            ("SimCT-Tradeify-2", "GC"): "GC DEC26",
        },
        executor_contracts(root="MYM", value="MYM SEP26"),
    )

    assert "contract_month_drift" not in codes(result, "warning")


def test_loader_indexes_continuous_and_month_contracts_by_canonical_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin the SQL/Python boundary: `MNQ.v.0` and `MNQ SEP26` share root MNQ."""
    seat_row = SimpleNamespace(_mapping={
        "ls_id": 1,
        "master": "SimCT-Tradeify-2",
        "instrument_id": "MNQ.v.0",
        "pfa_id": 33,
        "follower": "TDFY-1",
        "firm": "tradeify",
        "status": "eval_passed",
        "eval_start_date": date(2026, 7, 1),
        "role": "live",
        "execution_status": "execution_verified",
        "account_active": True,
    })
    recent_rows = [
        SimpleNamespace(_mapping={
            "account": "SimCT-Tradeify-2",
            "instrument_root": "MNQ",
            "instrument": "MNQ.v.0",
        }),
        SimpleNamespace(_mapping={
            "account": "SimCT-Tradeify-2",
            "instrument_root": "MGC",
            "instrument": "MGC DEC26",
        }),
    ]

    class FakeDb:
        def __init__(self) -> None:
            self.results = iter(([seat_row], [], recent_rows, []))
            self.sql: list[str] = []

        def __enter__(self) -> "FakeDb":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, statement: object) -> object:
            self.sql.append(str(statement))
            return SimpleNamespace(fetchall=lambda: next(self.results))

    fake_db = FakeDb()
    monkeypatch.setitem(
        sys.modules,
        "src.database.connection",
        SimpleNamespace(get_db=lambda: fake_db),
    )

    _, _, recent = load_db_state()

    assert recent == {
        ("simcttradeify2", "MNQ"): "MNQ.v.0",
        ("simcttradeify2", "MGC"): "MGC DEC26",
    }
    assert "split_part(split_part(BTRIM(instrument), ' ', 1), '.', 1)" in fake_db.sql[2]
    assert "nt_time DESC, id DESC" in fake_db.sql[2]


# --- Pending-execution seats are money seats for coverage (#2099) -----------------
# Live seats 1315/1326 (NG, execution_status='pending') traded through the executor's
# operator-direct authorization while the loader filtered them out, so their copier
# tabs sat on NG OCT26 for 10 days after the roll and only paged as a WARNING orphan.

def _pending_ng_seat(**kwargs: object) -> object:
    values: dict[str, object] = {
        "master": "SimCT-Apex-4",
        "instrument_id": "NG.v.0",
        "follower": "APEX2573690000066",
        "firm": "apex",
        "status": "eval",
        "eval_start_date": "2026-09-25",
        "execution_status": "pending",
    }
    values.update(kwargs)
    return eligible_seat(**values)


def _stale_ng_tab(
    master: str = "SimCT-Apex-4", follower: str = "APEX2573690000066",
) -> object:
    return tab(master=master, instrument="NG OCT26", followers=(CopierFollower(follower, True),))


def test_pending_execution_seat_on_stale_contract_is_critical_contract_month_drift() -> None:
    result = evaluate(
        [_pending_ng_seat()],
        [_stale_ng_tab()],
        [],
        {},
        executor_contracts(master="SimCT-Apex-4", root="NG", value="NG NOV26"),
    )

    assert codes(result, "critical") == ["contract_month_drift"]
    assert "expected_instrument=NG 11-26" in result.critical[0].detail
    assert "orphan_armed_tab" not in codes(result, "warning")


def test_loader_includes_pending_seats_and_active_prop_followers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    seat_row = SimpleNamespace(_mapping={
        "ls_id": 1315,
        "master": "SimCT-Apex-4",
        "instrument_id": "NG.v.0",
        "pfa_id": 66,
        "follower": "APEX2573690000066",
        "firm": "apex",
        "status": "eval",
        "eval_start_date": date(2026, 9, 25),
        "role": "live",
        "execution_status": "pending",
        "account_active": True,
    })
    follower_rows = [
        SimpleNamespace(_mapping={"account_name": "APEX2573690000066"}),
        SimpleNamespace(_mapping={"account_name": "BX103090-11"}),
    ]

    class FakeDb:
        def __init__(self) -> None:
            self.results = iter(([seat_row], [], [], follower_rows))
            self.sql: list[str] = []

        def __enter__(self) -> "FakeDb":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, statement: object) -> object:
            self.sql.append(str(statement))
            return SimpleNamespace(fetchall=lambda: next(self.results))

    fake_db = FakeDb()
    monkeypatch.setitem(
        sys.modules, "src.database.connection", SimpleNamespace(get_db=lambda: fake_db),
    )

    seats, _, _, active_followers = MODULE.load_db_state_with_followers()

    assert [(item.live_strategy_id, item.execution_status) for item in seats] == [("1315", "pending")]
    # Coverage must not filter on execution evidence: the executor trades any
    # enabled live seat it is authorized for, including pending ones.
    assert "execution_status IN" not in fake_db.sql[0]
    assert "ls.role = 'live'" in fake_db.sql[0]
    assert "pfa.status IN ('eval', 'eval_passed', 'pa_active', 'funded')" in fake_db.sql[0]
    assert "status IN ('eval', 'eval_passed', 'pa_active', 'funded')" in fake_db.sql[3]
    assert active_followers == frozenset({"apex2573690000066", "bx10309011"})


def test_repair_eligible_seats_drops_pending_execution_seats() -> None:
    """The 30s repair wrapper filters loader output before build_desired_state (#2099)."""
    verified = eligible_seat()
    pending = eligible_seat(execution_status="pending")
    assert MODULE.repair_eligible_seats([verified, pending]) == [verified]


def test_repair_wrapper_keeps_three_value_loader_contract_and_filters_seats() -> None:
    wrapper = (Path(MODULE.__file__).resolve().parent / "copier-desired-repair-wrapper.sh").read_text()
    assert "seats, _, _ = load_db_state()" in wrapper
    assert "seats = repair_eligible_seats(seats)" in wrapper


def test_desired_state_still_rejects_pending_execution_seats() -> None:
    """Detection widened for #2099; automated copier mutation did not."""
    with pytest.raises(ValueError, match="not execution-verified"):
        build_desired_state(
            [eligible_seat(execution_status="pending")], current_contracts(), exclusion_evidence(),
        )


def test_orphan_armed_tab_with_active_prop_follower_is_critical_with_stale_contract() -> None:
    result = evaluate(
        [],
        [_stale_ng_tab(master="SimCT-Bulenox-4", follower="BX103090-11")],
        [],
        {},
        {},
        active_followers={"BX103090-11"},
        front_contracts={"NG": "NG NOV26"},
    )

    assert codes(result, "critical") == ["orphan_armed_live_follower"]
    assert codes(result, "warning") == []
    detail = result.critical[0].detail
    assert "master=SimCT-Bulenox-4" in detail
    assert "live_followers=BX103090-11" in detail
    assert "stale_contract expected_front=NG 11-26" in detail


def test_orphan_live_follower_matches_normalized_account_and_current_contract() -> None:
    result = evaluate(
        [],
        [tab(master="SimCT-Bulenox-4", instrument="NG NOV26",
             followers=(CopierFollower("BX103090_11", True), CopierFollower("BX-OLD", True)))],
        [],
        {},
        {},
        active_followers={"BX103090-11"},
        front_contracts={"NG": "NG NOV26"},
    )

    assert codes(result, "critical") == ["orphan_armed_live_follower"]
    assert "live_followers=BX103090_11 " in result.critical[0].detail
    assert "stale_contract" not in result.critical[0].detail


def test_orphan_live_follower_reports_unresolved_front_contract() -> None:
    result = evaluate(
        [], [_stale_ng_tab(master="SimCT-Bulenox-4", follower="BX103090-11")], [], {}, {},
        active_followers={"BX103090-11"},
    )

    assert codes(result, "critical") == ["orphan_armed_live_follower"]
    assert "front_contract=unresolved" in result.critical[0].detail


@pytest.mark.parametrize("active", [None, set(), {"SOME-OTHER-ACCT"}])
def test_orphan_armed_tab_with_blown_or_unknown_follower_stays_warning(active: object) -> None:
    """Seat 1308 shape: CL tab armed only to blown followers keeps the WARNING."""
    result = evaluate(
        [],
        [tab(master="SimCT-Bulenox-3", instrument="CL NOV26",
             followers=(CopierFollower("BX-BLOWN-1", True),))],
        [],
        {},
        {},
        active_followers=active,
        front_contracts={"CL": "CL DEC26"},
    )

    assert codes(result, "critical") == []
    assert codes(result, "warning") == ["orphan_armed_tab"]


def test_front_contracts_resolve_once_per_armed_tab_root_and_tolerate_failures() -> None:
    calls: list[str] = []

    def resolver(instrument_id: str, *, ref_date: object = None) -> str:
        calls.append(instrument_id)
        if instrument_id == "ZZ.v.0":
            raise ValueError("unknown root")
        return {"NG.v.0": "NG 11-26", "CL.v.0": "CL 12-26"}[instrument_id]

    contracts = MODULE.resolve_front_contracts_for_tabs(
        [
            _stale_ng_tab(),
            _stale_ng_tab(master="SimCT-Bulenox-4", follower="BX103090-11"),
            tab(master="SimCT-Bulenox-3", instrument="CL NOV26",
                followers=(CopierFollower("BX-BLOWN-1", True),)),
            tab(master="SimCT-Off", instrument="GC DEC26",
                followers=(CopierFollower("X", False),)),
            tab(master="SimCT-Weird", instrument="ZZ DEC26"),
        ],
        resolver=resolver,
    )

    assert contracts == {"NG": "NG 11-26", "CL": "CL 12-26"}
    assert sorted(calls) == ["CL.v.0", "NG.v.0", "ZZ.v.0"]


def test_zero_roots_is_not_a_silent_clean_parse() -> None:
    with pytest.raises(ValueError, match="zero ApexCopierRootNode"):
        parse_copier_tabs("<Workspace><Controls /></Workspace>")


# --- Apex eval-age warnings (#1808) ------------------------------------------------
# Apex evals expire 30 calendar days after eval_start_date, no resets. No job ages
# out evals, so the reconciler must surface the age before a dead seat pages
# coverage alarms instead. The clock is injected; None skips the checks entirely.

def _eval_age_result(**seat_kwargs: object) -> object:
    values: dict[str, object] = {"firm": "apex", "status": "eval", "instrument_id": "NQ.v.0"}
    values.update(seat_kwargs)
    return evaluate(
        [seat(**values)],
        [tab(instrument="NQ SEP26")],
        [],
        {},
        executor_contracts(root="NQ", value="NQ SEP26"),
        today=date(2026, 9, 9),
    )


def test_apex_eval_inside_headstart_window_warns_approaching() -> None:
    result = _eval_age_result(eval_start_date="2026-08-13")  # 27 days old, 3d left

    assert result.critical == ()
    assert "eval_expiry_approaching" in codes(result, "warning")


def test_apex_eval_younger_than_headstart_gets_no_expiry_warning() -> None:
    result = _eval_age_result(eval_start_date="2026-08-25")  # 15 days old

    assert result.critical == ()
    assert codes(result, "warning") == []


def test_apex_eval_past_30_day_expiry_warns_pending_teardown() -> None:
    result = _eval_age_result(eval_start_date="2026-07-28")  # expired 2026-08-27

    assert result.critical == ()
    assert codes(result, "warning") == ["eval_expired_pending_teardown"]


def test_apex_expiry_warnings_detail_days_and_expected_expiry_date() -> None:
    result = _eval_age_result(eval_start_date="2026-07-28")

    detail = result.warning[0].detail
    assert "expired 13d ago" in detail
    assert "2026-08-27" in detail


def test_non_apex_eval_never_ages_out() -> None:
    result = evaluate(
        [seat(firm="tradeify", status="eval", eval_start_date="2026-06-26")],
        [tab()],
        [],
        {},
        executor_contracts(),
        today=date(2026, 9, 9),
    )

    assert result.critical == ()
    assert codes(result, "warning") == []


def test_apex_eval_passed_seat_is_not_expired_by_start_age() -> None:
    result = _eval_age_result(status="eval_passed", eval_start_date="2026-07-28")

    assert result.critical == ()
    assert codes(result, "warning") == []


def test_eval_age_checks_are_skipped_without_injected_clock() -> None:
    result = evaluate(
        [seat(firm="apex", status="eval", eval_start_date="2026-07-28")],
        [tab()],
        [],
        {},
        executor_contracts(),
    )

    assert result.critical == ()
    assert codes(result, "warning") == []


def test_unparseable_eval_start_date_warns_malformed() -> None:
    result = _eval_age_result(eval_start_date="not-a-date")

    assert result.critical == ()
    assert codes(result, "warning") == ["malformed_eval_start_date"]


def test_apex_eval_expiry_boundaries_6_5_and_0_days() -> None:
    # start such that days_left == 6 -> silent; == 5 -> approaching; == 0 -> expired today
    assert _eval_age_result(eval_start_date="2026-08-16").warning == ()
    assert codes(_eval_age_result(eval_start_date="2026-08-15"), "warning") == [
        "eval_expiry_approaching"
    ]
    expired_today = _eval_age_result(eval_start_date="2026-08-10")
    assert codes(expired_today, "warning") == ["eval_expired_pending_teardown"]
    assert "expired today" in expired_today.warning[0].detail


def test_datetime_eval_start_date_is_accepted_for_age_check() -> None:
    result = _eval_age_result(
        eval_start_date=datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)
    )

    assert result.critical == ()
    assert codes(result, "warning") == ["eval_expired_pending_teardown"]


def test_clean_fixture_matches_live_shape_with_only_w2_and_w3() -> None:
    result = evaluate(
        [seat(follower="TDFYSL50762429131", status="eval", eval_start_date=None)],
        [
            tab(followers=(
                CopierFollower("TDFYSL50762429131", True),
                CopierFollower("SimRalph-131", False),
            )),
            tab(
                master="SimCT-Bulenox-1",
                instrument="MYM SEP26",
                followers=(CopierFollower("BX-M103090070163", True),),
            ),
        ],
        [],
        {},
        executor_contracts(),
    )

    assert result.critical == ()
    assert codes(result, "warning") == ["missing_eval_start_date", "orphan_armed_tab"]


# --- Pre-deploy gate mode (#1380) -------------------------------------------------
# The gate runs BEFORE the money-path row is enabled, so it must not depend on an
# enabled `live_strategies` row existing. These cases pass `seats=[]` deliberately.

def test_gate_predeploy_blocks_when_no_tab_exists_for_the_target_instrument() -> None:
    """Counterfactual for #1380 window 1 (2026-07-10..17): SimCT-Tradeify-2 traded
    MNQ while the only MNQ tab was mastered by SimCT-Tradeify-1."""
    result = gate_evaluation(
        "SimCT-Tradeify-2", "MNQ", [], [tab()], [],
        "MNQ SEP26",
        follower="TDFYSL50762429131", firm="tradeify",
    )

    assert codes(result, "critical") == ["no_copier_tab"]


def test_gate_predeploy_blocks_when_follower_is_off_on_the_matching_tab() -> None:
    """Counterfactual for #1380 window 1b: the tab exists but the follower is OFF
    (1 of 36 fills copied)."""
    result = gate_evaluation(
        "SimCT-Tradeify-1", "MNQ", [],
        [tab(master="SimCT-Tradeify-1", instrument="MNQ SEP26",
             followers=(CopierFollower("TDFYSL50762429131", False),))],
        [], "MNQ SEP26", follower="TDFYSL50762429131", firm="tradeify",
    )

    assert codes(result, "critical") == ["follower_off"]


def test_gate_predeploy_blocks_on_firm_disallowed_symbol() -> None:
    """Counterfactual for #1380 window 2 (2026-07-22..28): ZN is disallowed for
    tradeify (#1324) AND had no tab — both must fire, independently."""
    result = gate_evaluation(
        "SimCT-Tradeify-2", "ZN", [], [tab()],
        [FirmInstrumentPolicy("tradeify", "ZN", "disallowed")],
        "ZN SEP26", follower="TDFYSL50762429131", firm="tradeify",
    )

    assert codes(result, "critical") == ["no_copier_tab", "firm_disallowed"]


def test_gate_fails_closed_when_it_could_only_evaluate_tab_existence() -> None:
    """A gate that silently checks less than it claims is the defect class, not the
    fix. With no enabled seat and no explicit follower/firm, only C1 is evaluable —
    so the gate must BLOCK on `insufficient_input`, never pass."""
    result = gate_evaluation("SimCT-Tradeify-2", "GC", [], [tab()], [], "GC AUG26")

    assert "insufficient_input" in codes(result, "critical")
    assert result.critical  # blocked, not mirrorable


def test_gate_passes_a_healthy_binding_across_the_apex_name_quirk() -> None:
    result = gate_evaluation(
        "SimCT-Apex-3", "NQ", [],
        [tab(master="SimCT-Apex3", instrument="NQ SEP26",
             followers=(CopierFollower("APEX2573690000060", True),))],
        [], "NQ SEP26", follower="APEX2573690000060", firm="apex",
    )

    assert result.critical == ()


def test_gate_route_payload_returns_the_exact_observed_current_contract() -> None:
    payload = gate_route_payload(
        "SimCT-Apex-3", "NQ.v.0", "APEX2573690000060",
        [tab(master="SimCT-Apex3", instrument="NQ SEP26",
             followers=(CopierFollower("APEX2573690000060", True),))],
        "NQ SEP26",
    )

    assert payload == {
        "requested_master": "SimCT-Apex-3",
        "observed_master": "SimCT-Apex3",
        "instrument_root": "NQ",
        "observed_instrument": "NQ SEP26",
        "resolved_contract": "NQ 09-26",
        "follower": "APEX2573690000060",
        "follower_on": True,
    }


def test_gate_route_payload_fails_closed_on_ambiguous_normalized_master() -> None:
    with pytest.raises(ValueError, match="ambiguous copier tabs"):
        gate_route_payload(
            "SimCT-Apex-3", "NQ", "APEX2573690000060",
            [
                tab(master="SimCT-Apex3", instrument="NQ SEP26"),
                tab(master="SimCT_Apex_3", instrument="NQ SEP26"),
            ],
            "NQ SEP26",
        )


def test_gate_derives_follower_and_firm_from_an_already_enabled_seat() -> None:
    """Omitting --check-follower/--check-firm is only valid when re-checking a seat
    that is already enabled — then the seat row supplies them."""
    result = gate_evaluation(
        "SimCT-Tradeify-2", "GC",
        [seat(follower="TDFYSL50762429131")],
        [tab(followers=(CopierFollower("TDFYSL50762429131", True),))],
        [], "GC AUG26",
    )

    assert result.critical == ()
    assert result.seats == 1


@pytest.mark.parametrize("root", ["M2K", "MNQ", "MYM"])
def test_executor_authority_rolls_september_to_december_on_expiry_week_tuesday(
    root: str,
) -> None:
    """Pin the same 2026 roll boundary used by the next live order."""
    before_roll = datetime(2026, 9, 14, 12, tzinfo=timezone.utc)
    at_roll = datetime(2026, 9, 15, 12, tzinfo=timezone.utc)

    assert resolve_executor_contract(f"{root}.v.0", ref_date=before_roll) == f"{root} 09-26"
    assert resolve_executor_contract(f"{root}.v.0", ref_date=at_roll) == f"{root} 12-26"


@pytest.mark.parametrize("root", ["M2K", "MNQ", "MYM"])
def test_2026_09_17_roll_boundary_blocks_stale_september_tab_in_gate_and_full(
    root: str,
) -> None:
    """The Sep→Dec 2026 index roll must block an armed Sep Copier tab.

    This includes the production miss from 2026-09-17 (M2K DEC26 executor
    authority versus an M2K SEP26 tab) and keeps MNQ/MYM on the same boundary.
    """
    master = "SimCT-Tradeify-3"
    follower = "TDFYSL50948981871"
    seat_for_root = seat(
        master=master,
        instrument_id=f"{root}.v.0",
        follower=follower,
    )
    stale_tab = tab(
        master=master,
        instrument=f"{root} SEP26",
        followers=(CopierFollower(follower, True),),
    )
    expected = f"{root} DEC26"

    gate = gate_evaluation(
        master,
        f"{root}.v.0",
        [],
        [stale_tab],
        [],
        expected,
        follower=follower,
        firm="tradeify",
    )
    assert codes(gate, "critical") == ["contract_month_drift"]

    full = evaluate(
        [seat_for_root],
        [stale_tab],
        [],
        {(master, root): f"{root} SEP26"},
        {(master, root): expected},
        today=date(2026, 9, 17),
    )
    assert codes(full, "critical") == ["contract_month_drift"]
    assert "contract_month_drift" not in codes(full, "warning")


@pytest.mark.parametrize("root", ["M2K", "MNQ", "MYM"])
def test_correct_december_roll_is_clean_with_september_historical_fill(root: str) -> None:
    """Historical last-fill month cannot dirty a correctly rolled route."""
    master = "SimCT-Tradeify-3"
    follower = "TDFYSL50948981871"
    expected = f"{root} DEC26"
    current_tab = tab(
        master=master,
        instrument=expected,
        followers=(CopierFollower(follower, True),),
    )
    result = evaluate(
        [seat(master=master, instrument_id=f"{root}.v.0", follower=follower)],
        [current_tab],
        [],
        {(master, root): f"{root} SEP26"},
        {(master, root): expected},
        today=date(2026, 9, 17),
    )
    assert result.critical == ()
    assert "contract_month_drift" not in codes(result, "warning")


def test_contract_authority_is_required_and_fails_closed_when_malformed() -> None:
    route_seat = seat(master="SimCT-Tradeify-3", instrument_id="M2K.v.0")
    route_tab = tab(master="SimCT-Tradeify-3", instrument="M2K DEC26")
    with pytest.raises(ValueError, match="executor current contract authority is missing"):
        evaluate([route_seat], [route_tab], [], {}, {})

    for malformed in ("", "M2K", "M2K 13-26", "M2K DEC26 EXTRA"):
        with pytest.raises(ValueError, match="executor current contract"):
            evaluate(
                [route_seat],
                [route_tab],
                [],
                {},
                {("SimCT-Tradeify-3", "M2K"): malformed},
            )


@pytest.mark.parametrize("malformed", ["", "M2K", "M2K 13-26", "M2K DEC26 EXTRA"])
def test_gate_fails_closed_on_missing_or_malformed_contract_authority(malformed: str) -> None:
    with pytest.raises(ValueError, match="executor current contract"):
        gate_evaluation(
            "SimCT-Tradeify-3",
            "M2K.v.0",
            [],
            [tab(master="SimCT-Tradeify-3", instrument="M2K DEC26")],
            [],
            malformed,
            follower="TDFYSL50948981871",
            firm="tradeify",
        )


def test_desired_state_requires_attested_exclusion_evidence() -> None:
    with pytest.raises(ValueError, match="exclusion evidence"):
        build_desired_state(
            [eligible_seat()], current_contracts(), None,
        )
    with pytest.raises(ValueError, match="exclusion evidence"):
        build_desired_state(
            [eligible_seat()], current_contracts(),
            ExclusionEvidence("reviewed:1617", (), declared=1),
        )


def test_desired_state_accepts_explicit_empty_exclusion_evidence() -> None:
    desired = build_desired_state(
        [eligible_seat()], current_contracts(),
        exclusion_evidence(source="reviewed:1617:no-exclusions"),
    )
    assert len(desired.routes) == 1
    assert desired.routes[0].resolved_contract == "GC 08-26"


def test_desired_state_excludes_only_exact_route() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-1", "temporary test isolation",
    )
    desired = build_desired_state(
        [eligible_seat()], current_contracts(),
        exclusion_evidence((exclusion,)),
    )
    assert desired.routes == ()
    assert desired.exclusions[0].resolved_contract == "GC 08-26"
    assert desired.exclusions[0].reason == exclusion.reason


@pytest.mark.parametrize("status", ["pa_pending", "payout_received"])
def test_desired_state_rejects_statuses_outside_authoritative_loader_universe(status: str) -> None:
    with pytest.raises(ValueError, match="ineligible follower status"):
        build_desired_state(
            [eligible_seat(status=status)], current_contracts(), exclusion_evidence(),
        )


@pytest.mark.parametrize(
    "observed,expected_status,expected_action",
    [
        ([], "missing_tab", "create_tab"),
        ([tab(instrument="GC DEC26")], "wrong_contract", "repair_contract"),
        ([tab(followers=(CopierFollower("TDFY-1", False),))], "follower_off", "arm_follower"),
        ([tab(followers=(CopierFollower("OTHER", True),))], "missing_follower", "add_follower"),
    ],
)
def test_plan_reports_exact_route_repair_needed(
    observed: list[object], expected_status: str, expected_action: str,
) -> None:
    desired = build_desired_state(
        [eligible_seat()], current_contracts(),
        exclusion_evidence(),
    )
    plan = plan_copier_state(desired, observed or [tab(master="Other", instrument="MNQ SEP26")])
    expected = [(expected_status, expected_action)]
    if not observed or expected_status in {"wrong_contract", "missing_follower"}:
        expected.append(("orphan_armed_tab", "manual_review"))
    assert [(item.status, item.action) for item in plan.diffs] == expected


def test_plan_is_idempotently_converged_after_exact_repair() -> None:
    desired = build_desired_state(
        [eligible_seat()], current_contracts(),
        exclusion_evidence(),
    )
    plan = plan_copier_state(desired, [tab(instrument="GC AUG26")])
    assert plan.converged
    assert plan.diffs == ()


def test_plan_rejects_ambiguous_tabs_and_bad_contract_evidence() -> None:
    with pytest.raises(ValueError, match="authoritative current contract"):
        build_desired_state(
            [eligible_seat()], current_contracts("GC"),
            exclusion_evidence(),
        )
    desired = build_desired_state(
        [eligible_seat()], current_contracts(),
        exclusion_evidence(),
    )
    with pytest.raises(ValueError, match="ambiguous copier tabs"):
        plan_copier_state(desired, [tab(), tab()])


def test_plan_rejects_alias_master_and_nonboolean_armed_state() -> None:
    desired = build_desired_state(
        [eligible_seat(master="SimCT-Apex-3")],
        {("SimCT-Apex-3", "GC"): "GC AUG26"},
        exclusion_evidence(),
    )
    with pytest.raises(ValueError, match="malformed follower"):
        plan_copier_state(
            desired,
            [CopierTab("SimCT-Apex-3", "GC AUG26", (CopierFollower("TDFY-1", "false"),))],
        )
    alias = CopierTab("SimCT_Apex-3", "GC AUG26", (CopierFollower("TDFY-1", True),))
    plan = plan_copier_state(desired, [alias])
    assert [(item.status, item.action) for item in plan.diffs] == [
        ("identity_mismatch", "manual_review"), ("orphan_armed_tab", "manual_review"),
    ]


def test_excluded_route_armed_is_an_explicit_disarm_plan() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-1", "temporary test isolation",
    )
    desired = build_desired_state(
        [eligible_seat()], current_contracts(), exclusion_evidence((exclusion,)),
    )
    plan = plan_copier_state(desired, [tab(instrument="GC AUG26")])
    assert [(item.status, item.action) for item in plan.diffs] == [
        ("excluded_route_armed", "disarm_follower"),
    ]
    assert not plan.converged


def test_excluded_route_missing_requires_manual_review() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-1", "temporary test isolation",
    )
    desired = build_desired_state(
        [eligible_seat()], current_contracts(), exclusion_evidence((exclusion,)),
    )
    plan = plan_copier_state(desired, [tab(master="Other-Master", instrument="MNQ SEP26")])
    assert [(item.status, item.action) for item in plan.diffs] == [
        ("excluded_route_missing", "manual_review"), ("orphan_armed_tab", "manual_review"),
    ]


def test_orphan_armed_follower_requires_manual_review() -> None:
    desired = build_desired_state(
        [eligible_seat()], current_contracts(), exclusion_evidence(),
    )
    plan = plan_copier_state(
        desired,
        [tab(master="Other-Master", followers=(CopierFollower("UNKNOWN", True),))],
    )
    assert [(item.status, item.action) for item in plan.diffs] == [
        ("missing_tab", "create_tab"), ("orphan_armed_tab", "manual_review"),
    ]


def test_exclusion_master_near_miss_fails_closed_before_desired_state() -> None:
    exclusion = CopierExclusion(
        "SimCT_Tradeify-2", "GC", "GC AUG26", "TDFY-1", "temporary test isolation",
    )
    with pytest.raises(ValueError, match="identity mismatch"):
        build_desired_state(
            [eligible_seat()], current_contracts(), exclusion_evidence((exclusion,)),
        )


def test_exclusion_follower_near_miss_fails_closed_before_desired_state() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY_1", "temporary test isolation",
    )
    with pytest.raises(ValueError, match="identity mismatch"):
        build_desired_state(
            [eligible_seat()], current_contracts(), exclusion_evidence((exclusion,)),
        )


def test_exclusion_for_nonexistent_follower_fails_closed() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-9", "temporary test isolation",
    )
    with pytest.raises(ValueError, match="does not match an eligible seat"):
        build_desired_state(
            [eligible_seat()], current_contracts(), exclusion_evidence((exclusion,)),
        )


def test_exclusion_attestation_must_be_fresh_for_current_contract() -> None:
    exclusion = CopierExclusion(
        "SimCT-Tradeify-2", "GC", "GC AUG26", "TDFY-1", "temporary test isolation",
    )
    with pytest.raises(ValueError, match="stale for the current contract"):
        build_desired_state(
            [eligible_seat()], current_contracts("GC SEP26"), exclusion_evidence((exclusion,)),
        )


def test_old_exclusion_attestation_cannot_silently_rearm_route() -> None:
    old = datetime.now(timezone.utc) - timedelta(minutes=6)
    with pytest.raises(ValueError, match="exclusion attestation is stale"):
        build_desired_state(
            [eligible_seat()], current_contracts(), exclusion_evidence(attested_at=old),
        )


def test_future_exclusion_attestation_is_rejected_with_injected_observation_time() -> None:
    future = datetime(2026, 9, 8, 12, 5, tzinfo=timezone.utc)
    observed = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
    evidence = exclusion_evidence(attested_at=future)
    with pytest.raises(ValueError, match="exclusion attestation is stale"):
        build_desired_state([eligible_seat()], current_contracts(), evidence, observed_at=observed)


def test_exact_and_alias_master_tabs_require_manual_review() -> None:
    desired = build_desired_state([eligible_seat()], current_contracts(), exclusion_evidence())
    plan = plan_copier_state(
        desired,
        [tab(), tab(master="SimCT_Tradeify-2")],
    )
    assert [(item.status, item.action) for item in plan.diffs] == [
        ("identity_mismatch", "manual_review"), ("orphan_armed_tab", "manual_review"),
    ]


def test_follower_dash_underscore_near_miss_requires_manual_review() -> None:
    desired = build_desired_state([eligible_seat()], current_contracts(), exclusion_evidence())
    plan = plan_copier_state(
        desired,
        [tab(followers=(CopierFollower("TDFY_1", True),))],
    )
    assert [(item.status, item.action) for item in plan.diffs] == [
        ("identity_mismatch", "manual_review"), ("orphan_armed_tab", "manual_review"),
    ]
