from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path

import pytest


def load_module():
    path = Path(__file__).resolve().parents[1] / "campaign_reverse_checks.py"
    spec = importlib.util.spec_from_file_location("campaign_reverse_checks", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def healthy_payload(now: str):
    return {
        "plan": {"id": 11, "mode": "bounded_write", "input_as_of": now},
        "freshness": [{"producer": producer, "observed_at": now, "is_fresh": True} for producer in
                      ("catalog", "archetype_verifier", "seat_evidence")],
        "ledger": {"planned_count": 2, "applied_count": 2},
        "accounts": {"ralph_names": ["SimRalph-1", "SimRalph-2"], "nt_names": ["SimRalph-1", "SimRalph-2"]},
        "capacity": {"active_bench_accounts": 2, "occupied_active_bench_seats": 2, "safe_capacity_ceiling": 3, "measured_at": now},
        "digest": {"trading_date": "2026-07-18", "delivered_at": now, "part_count": 1,
                   "actionable_signals": [], "actionable_new_count": 0,
                   "actionable_carried_count": 0},
        "certificates": {
            "granting_event_count": 2,
            "unbacked_event_count": 0,
            "unbacked_event_ids": [],
            "orphan_fingerprint_event_count": 0,
            "orphan_fingerprint_event_ids": [],
        },
        "activation": {
            "contract_since": "2026-08-10T00:00:00Z",
            "inspected_count": 1,
            "post_contract_count": 1,
            "legacy_transitions_excluded": 10,
            "transitions": [complete_transition()],
        },
    }


ACTIVATION_MODES = (
    "catalog_report_only", "controller_observe_only", "controller_bounded_write",
    "controller_full_campaign", "remediation_judge_observe_only", "auto_file",
    "auto_patch_draft_pr", "auto_merge_classifier_infra", "auto_merge_sim_canary_executor",
    "full_automatic_rollout",
)


def complete_transition(**overrides):
    transition = {
        "id": 11, "mode": "controller_bounded_write",
        "previous_enabled": False, "new_enabled": True,
        "states_before_mode_enabled": False,
        "evidence_keys": ["campaign_health", "captured_at", "git_head", "slo_snapshot", "states_before"],
        "captured_at": "2026-08-10T14:00:00+00:00", "captured_at_type": "string",
        "campaign_health_type": "null",
        "states_before_type": "array", "states_before_length": 10,
        "states_before_modes": list(ACTIVATION_MODES),
        "slo_snapshot": {
            "available": True, "source": "evidence_velocity_campaign_reverse_check_results",
            "receipt_id": 8, "run_at": "2026-08-10T13:00:00+00:00", "reason": "ok",
            "failing_checks": [], "status": "healthy",
        },
        "slo_receipt": {"id": 8, "run_at": "2026-08-10T13:00:00+00:00",
                        "status": "healthy", "failing_checks": []},
    }
    transition.update(overrides)
    return transition


def activation_check(module, payload, now):
    return next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "activation_transitions_record_required_evidence")


def no_promotion():
    return {"result": "not_applicable", "reasons": ["no_promoted_canary_rollout"]}


def healthy_scheduler(box="discovery", units=None, **overrides):
    units = units if units is not None else [
        {"unit": "ralph-nightly-batch.timer", "state": "enabled"},
        {"unit": "ralph-campaign-reverse-checks.timer", "state": "enabled"},
    ]
    scheduler = {
        "scope": "box_local", "box": box, "ownership_source": "systemd/UNITS_MANIFEST.tsv",
        "declared_count": len(units), "units": units, "available": True, "reason": "ok",
    }
    scheduler.update(overrides)
    return scheduler


def scheduler_check(module, now, scheduler):
    return next(check for check in module.evaluate_checks(
        healthy_payload(now.isoformat()), ["SimRalph-1", "SimRalph-2"], now, no_promotion(), scheduler
    ) if check["id"] == "declared_timers_enabled_on_this_box")


def test_reverse_checks_accept_fresh_reconciled_evidence():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    checks = module.evaluate_checks(
        healthy_payload(now.isoformat()),
        ["SimRalph-1", "SimRalph-2"],
        now,
        no_promotion(),
        healthy_scheduler(),
    )
    assert all(check["ok"] for check in checks)


def certificate_check(module, payload, now):
    return next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "certificate_grants_backed_by_current_fingerprint_evidence")


def test_healthy_certificates_payload_passes_reverse_check():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    check = certificate_check(module, healthy_payload(now.isoformat()), now)
    assert check["ok"]
    assert check["evidence"]["reason"] == "ok"


def test_missing_certificates_payload_fails_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    del payload["certificates"]
    check = certificate_check(module, payload, now)
    assert not check["ok"]
    assert check["evidence"] == {
        "granting_event_count": None,
        "unbacked_event_count": None,
        "unbacked_event_ids": [],
        "orphan_fingerprint_event_count": None,
        "orphan_fingerprint_event_ids": [],
        "reason": "certificate_payload_missing",
    }


def test_boolean_granting_event_count_fails_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["certificates"]["granting_event_count"] = True
    check = certificate_check(module, payload, now)
    assert not check["ok"]
    assert check["evidence"]["reason"] == "certificate_payload_missing"


def test_unbacked_certificate_grant_fails_reverse_check():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["certificates"]["unbacked_event_count"] = 1
    payload["certificates"]["unbacked_event_ids"] = [17]
    check = certificate_check(module, payload, now)
    assert not check["ok"]
    assert check["evidence"]["reason"] == "unbacked_certificate_grant"


def test_unbacked_certificate_count_fails_with_empty_id_sample():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["certificates"]["unbacked_event_count"] = 1
    check = certificate_check(module, payload, now)
    assert not check["ok"]
    assert check["evidence"]["reason"] == "unbacked_certificate_grant"


def test_orphan_certificate_fingerprint_fails_reverse_check():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["certificates"]["orphan_fingerprint_event_count"] = 1
    payload["certificates"]["orphan_fingerprint_event_ids"] = [19]
    check = certificate_check(module, payload, now)
    assert not check["ok"]
    assert check["evidence"]["reason"] == "certificate_fingerprint_absent_from_current_catalog"


def test_orphan_certificate_count_fails_with_empty_id_sample():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["certificates"]["orphan_fingerprint_event_count"] = 1
    check = certificate_check(module, payload, now)
    assert not check["ok"]
    assert check["evidence"]["reason"] == "certificate_fingerprint_absent_from_current_catalog"


def test_boolean_unbacked_event_count_fails_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["certificates"]["unbacked_event_count"] = True
    check = certificate_check(module, payload, now)
    assert not check["ok"]
    assert check["evidence"]["reason"] == "certificate_payload_missing"


def test_zero_granting_events_with_well_formed_payload_passes():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["certificates"] = {
        "granting_event_count": 0,
        "unbacked_event_count": 0,
        "unbacked_event_ids": [],
        "orphan_fingerprint_event_count": 0,
        "orphan_fingerprint_event_ids": [],
    }
    check = certificate_check(module, payload, now)
    assert check["ok"]
    assert check["evidence"]["reason"] == "ok"


def test_reverse_checks_fail_loud_for_stale_ledger_and_account_disagreement():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload("2026-07-17T00:00:00+00:00")
    payload["ledger"] = {"planned_count": 2, "applied_count": 1}
    payload["accounts"]["nt_names"] = ["SimRalph-1"]
    payload["capacity"]["measured_at"] = now.isoformat()
    checks = module.evaluate_checks(payload, ["SimRalph-1"], now, no_promotion(), healthy_scheduler())
    failed = {check["id"] for check in checks if not check["ok"]}
    assert failed == {
        "daily_producers_and_controller_fresh",
        "allocator_planned_writes_equal_applied_writes",
        "nt_crosstrade_ralph_account_namespace_reconciled",
        "daily_digest_delivered_within_26h",
    }


@pytest.mark.parametrize("mode,planned,applied,ok", [
    ("observe", 2, 0, True),
    ("observe", 2, 2, False),
    ("observe", 0, 1, False),
    ("observe", None, 0, False),
    ("observe", 2, None, False),
    ("observe", 2, False, False),
    (None, 0, 0, False),
    ("unknown", 0, 0, False),
    ("bounded_write", 2, 1, False),
    ("campaign", 2, 2, True),
])
def test_allocator_write_audit_respects_persisted_plan_mode(mode, planned, applied, ok):
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["plan"]["mode"] = mode
    payload["ledger"] = {"planned_count": planned, "applied_count": applied}
    checks = module.evaluate_checks(payload, ["SimRalph-1", "SimRalph-2"], now,
                                    no_promotion(), healthy_scheduler())
    check = next(c for c in checks if c["id"] == "allocator_planned_writes_equal_applied_writes")
    assert check["ok"] is ok
    assert check["evidence"]["mode"] == mode


def test_canary_deploy_verification_is_blocking_after_a_promotion():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    failed_deploy = {
        "result": "fail",
        "reasons": ["running_service_exact_commit"],
        "expected_commit": "a" * 40,
    }
    checks = module.evaluate_checks(
        healthy_payload(now.isoformat()),
        ["SimRalph-1", "SimRalph-2"],
        now,
        failed_deploy,
        healthy_scheduler(),
    )
    failed = {check["id"] for check in checks if not check["ok"]}
    assert failed == {"canary_expected_commit_and_canary_first_verified"}


def test_missing_digest_receipt_is_blocking_and_fails_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    del payload["digest"]
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert not check["ok"]
    assert check["blocking"]
    assert check["evidence"]["reason"] == "no_delivery_receipt"


def test_stale_digest_receipt_fails_reverse_check():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["digest"]["delivered_at"] = "2026-07-17T12:59:59+00:00"
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "delivery_stale"


def test_unparseable_digest_receipt_fails_reverse_check():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["digest"]["delivered_at"] = "not-a-timestamp"
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "unparseable_delivered_at"


def test_fresh_digest_receipt_passes_reverse_check():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    check = next(check for check in module.evaluate_checks(
        healthy_payload(now.isoformat()), ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert check["ok"]
    assert check["evidence"]["reason"] == "ok"


def test_fresh_digest_without_actionability_fails_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    del payload["digest"]["actionable_signals"]
    del payload["digest"]["actionable_new_count"]
    del payload["digest"]["actionable_carried_count"]
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "digest_actionability_unrecorded"


def test_fresh_digest_actionability_evidence_passes_and_carries_counts():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["digest"].update({
        "actionable_signals": [{"kind": "slo_alert", "key": "capacity"}],
        "actionable_new_count": 1,
        "actionable_carried_count": 2,
    })
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert check["ok"]
    assert check["evidence"]["actionable_new_count"] == 1
    assert check["evidence"]["actionable_carried_count"] == 2


def test_boolean_or_negative_digest_actionability_counts_fail_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    for count in (True, -1):
        payload = healthy_payload(now.isoformat())
        payload["digest"]["actionable_new_count"] = count
        check = next(check for check in module.evaluate_checks(
            payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
        ) if check["id"] == "daily_digest_delivered_within_26h")
        assert not check["ok"]
        assert check["evidence"]["reason"] == "digest_actionability_unrecorded"


def test_delivered_digest_with_unavailable_campaign_is_blocking():
    """The 2026-08-03 production shape: a digest delivered daily whose campaign block
    was one 'unavailable' line for want of RALPH_API_INTERNAL_SECRET in engine/.env.
    Delivery freshness cannot see it; the actionability record can."""
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["digest"].update({
        "actionable_signals": [{"kind": "campaign_unavailable", "key": "campaign_unavailable"}],
        "actionable_new_count": 1,
        "actionable_carried_count": 0,
    })
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "digest_campaign_unavailable"
    assert check["evidence"]["campaign_unavailable"] is True


def test_readable_campaign_digest_reports_no_unavailability():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["digest"].update({
        "actionable_signals": [{"kind": "slo_stop", "key": "ledger_counters_zero"}],
        "actionable_new_count": 1,
        "actionable_carried_count": 0,
    })
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert check["ok"]
    assert check["evidence"]["campaign_unavailable"] is False


def test_unrecorded_actionability_precedes_campaign_unavailability():
    """An absent record must never be graded as a readable campaign."""
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["digest"]["actionable_signals"] = None
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "digest_actionability_unrecorded"


def test_stale_digest_precedes_missing_actionability_reason():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["digest"].update({"delivered_at": "2026-07-17T12:59:59+00:00", "actionable_signals": None})
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "daily_digest_delivered_within_26h")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "delivery_stale"


def test_missing_capacity_fails_closed_as_unmeasured():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    del payload["capacity"]
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "configured_capacity_within_measured_safe_ceiling")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "ceiling_unmeasured"


def test_stale_capacity_evidence_fails_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["capacity"]["measured_at"] = "2026-07-17T12:59:59+00:00"
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "configured_capacity_within_measured_safe_ceiling")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "ceiling_evidence_stale"


def test_capacity_above_fresh_ceiling_fails_closed():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["capacity"]["occupied_active_bench_seats"] = 4
    check = next(check for check in module.evaluate_checks(
        payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "configured_capacity_within_measured_safe_ceiling")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "ceiling_exceeded"


def test_capacity_under_fresh_ceiling_passes():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    check = next(check for check in module.evaluate_checks(
        healthy_payload(now.isoformat()), ["SimRalph-1", "SimRalph-2"], now, no_promotion()
    ) if check["id"] == "configured_capacity_within_measured_safe_ceiling")
    assert check["ok"]
    assert check["evidence"]["reason"] == "ok"


def test_producer_has_no_money_path_write_statement():
    source = (Path(__file__).resolve().parents[1] / "campaign_reverse_checks.py").read_text()
    assert "INSERT INTO evidence_velocity_campaign_reverse_check_results" in source
    for table in ("live_strategies", "forward_test_bench", "prop_farm_accounts", "risk_config"):
        assert f"INSERT INTO {table}" not in source
        assert f"UPDATE {table}" not in source
        assert f"DELETE FROM {table}" not in source


def test_database_connections_require_explicit_separate_reader_and_writer_config(monkeypatch):
    module = load_module()
    for key in list(module.os.environ):
        if key.startswith("CAMPAIGN_REVERSE_CHECK_"):
            monkeypatch.delenv(key, raising=False)
    try:
        module.database_connection("WRITER")
        assert False, "missing writer identity must fail loud"
    except RuntimeError as error:
        assert "CAMPAIGN_REVERSE_CHECK_WRITER_USER" in str(error)
    for kind, user in (("READER", "ralph"), ("WRITER", "fixture-independent-producer")):
        for key, value in {"HOST": "127.0.0.1", "PORT": "5432", "DB": "fixture", "USER": user, "PASSWORD": "secret"}.items():
            monkeypatch.setenv(f"CAMPAIGN_REVERSE_CHECK_{kind}_{key}", value)
    writer_env, writer_command = module.database_connection("WRITER")
    reader_env, reader_command = module.database_connection("READER")
    assert writer_env["PGPASSWORD"] == "secret"
    assert "fixture-independent-producer" in writer_command
    assert "ralph" in reader_command
    monkeypatch.setenv("CAMPAIGN_REVERSE_CHECK_WRITER_USER", "ralph")
    try:
        module.database_connection("WRITER")
        assert False, "writer must not use the runtime/read role"
    except RuntimeError as error:
        assert "distinct" in str(error)


def test_daily_run_does_not_query_the_unmigrated_drill_request_queue(monkeypatch):
    """The ordinary daily producer must run before the #1511 request-table migration."""
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    appended = []
    monkeypatch.setattr(module, "utc_now", lambda: now)
    monkeypatch.setattr(
        module,
        "pending_drill_canary_requests",
        lambda: (_ for _ in ()).throw(AssertionError("daily run queried drill request queue")),
    )
    monkeypatch.setattr(module, "read_database_payload", lambda: healthy_payload(now.isoformat()))
    monkeypatch.setattr(module, "fetch_crosstrade_names", lambda: ["SimRalph-1", "SimRalph-2"])
    monkeypatch.setattr(module, "run_canary_deploy_verification", no_promotion)
    monkeypatch.setattr(module, "probe_scheduler_enablement", healthy_scheduler)
    monkeypatch.setattr(
        module,
        "append_receipt",
        lambda status, plan_id, checks, payload, token=None: appended.append(token) or "receipt-hash",
    )
    monkeypatch.setattr(module, "telegram_failure", lambda message: (_ for _ in ()).throw(AssertionError(message)))

    assert module.main([]) == 0
    assert appended == [None]


def test_request_poll_missing_reader_credentials_pages_once_then_exits_nonzero(tmp_path, monkeypatch):
    module = load_module()
    for key in list(module.os.environ):
        if key.startswith("CAMPAIGN_REVERSE_CHECK_READER_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_STATE_FILE_ENV, str(tmp_path / "poll-alert.json"))
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, str(tmp_path / "poll-alert-fallback.json"))
    alerts = []
    monkeypatch.setattr(module, "telegram_failure", lambda message: alerts.append(message) or True)

    assert module.main(["--consume-drill-requests"]) == 1
    assert module.main(["--consume-drill-requests"]) == 1
    assert len(alerts) == 1
    assert "FAILED" in alerts[0]


@pytest.mark.parametrize("state_failure", ("read", "write", "replace"))
def test_request_poll_primary_state_failure_uses_fallback_across_poll_invocations(
    tmp_path, monkeypatch, state_failure,
):
    module = load_module()
    state_path = tmp_path / "poll-alert.json"
    fallback_path = tmp_path / "poll-alert-fallback.json"
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_STATE_FILE_ENV, str(state_path))
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, str(fallback_path))
    for key in list(module.os.environ):
        if key.startswith("CAMPAIGN_REVERSE_CHECK_READER_"):
            monkeypatch.delenv(key, raising=False)
    if state_failure == "read":
        original_read_text = module.Path.read_text

        def primary_read_fails(path, *args, **kwargs):
            if path == state_path:
                raise OSError("primary state read denied")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(module.Path, "read_text", primary_read_fails)
    elif state_failure == "write":
        original_write = module._write_request_poll_alert_state

        def primary_write_fails(path, state):
            if path == state_path:
                raise OSError("primary state write denied")
            return original_write(path, state)

        monkeypatch.setattr(module, "_write_request_poll_alert_state", primary_write_fails)
    else:
        original_replace = module.os.replace

        def primary_replace_fails(source, destination):
            if Path(destination) == state_path:
                raise OSError("primary state replace denied")
            return original_replace(source, destination)

        monkeypatch.setattr(module.os, "replace", primary_replace_fails)
    alerts = []
    monkeypatch.setattr(module, "telegram_failure", lambda message: alerts.append(message) or True)

    assert module.main(["--consume-drill-requests"]) == 1
    assert module.main(["--consume-drill-requests"]) == 1
    assert len(alerts) == 1
    assert "FAILED" in alerts[0]
    assert module.json.loads(fallback_path.read_text())["backoff_seconds"] == 300


def test_request_poll_recovered_empty_primary_honors_active_fallback_claim(tmp_path, monkeypatch):
    module = load_module()
    primary_path = tmp_path / "poll-alert.json"
    fallback_path = tmp_path / "poll-alert-fallback.json"
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_STATE_FILE_ENV, str(primary_path))
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, str(fallback_path))
    for key in list(module.os.environ):
        if key.startswith("CAMPAIGN_REVERSE_CHECK_READER_"):
            monkeypatch.delenv(key, raising=False)
    original_write = module._write_request_poll_alert_state

    def primary_write_fails(path, state):
        if path == primary_path:
            raise OSError("transient primary state outage")
        return original_write(path, state)

    monkeypatch.setattr(module, "_write_request_poll_alert_state", primary_write_fails)
    alerts = []
    monkeypatch.setattr(module, "telegram_failure", lambda message: alerts.append(message) or True)

    assert module.main(["--consume-drill-requests"]) == 1
    assert len(alerts) == 1
    assert fallback_path.is_file()
    monkeypatch.setattr(module, "_write_request_poll_alert_state", original_write)

    assert module.main(["--consume-drill-requests"]) == 1
    assert len(alerts) == 1
    assert module.json.loads(primary_path.read_text()) == module.json.loads(fallback_path.read_text())


def test_request_poll_recovered_empty_primary_preserves_expired_capped_fallback_progression(tmp_path, monkeypatch):
    module = load_module()
    primary_path = tmp_path / "poll-alert.json"
    fallback_path = tmp_path / "poll-alert-fallback.json"
    now = datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_STATE_FILE_ENV, str(primary_path))
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, str(fallback_path))
    monkeypatch.setattr(module, "utc_now", lambda: now)
    for key in list(module.os.environ):
        if key.startswith("CAMPAIGN_REVERSE_CHECK_READER_"):
            monkeypatch.delenv(key, raising=False)
    failure_key = module.hashlib.sha256("reader_credentials_missing".encode()).hexdigest()
    fallback_path.write_text(module.canonical_json({
        "version": 1,
        "failure_key": failure_key,
        "notified_at": (now - timedelta(seconds=3600)).isoformat(),
        "backoff_seconds": 3600,
    }))
    alerts = []
    monkeypatch.setattr(module, "telegram_failure", lambda message: alerts.append(message) or True)

    assert module.main(["--consume-drill-requests"]) == 1
    assert module.main(["--consume-drill-requests"]) == 1
    assert len(alerts) == 1
    expected = {
        "version": 1,
        "failure_key": failure_key,
        "notified_at": now.isoformat(),
        "backoff_seconds": 3600,
    }
    assert module.json.loads(primary_path.read_text()) == expected
    assert module.json.loads(fallback_path.read_text()) == expected


def test_request_poll_all_state_paths_unavailable_still_attempts_first_alert(tmp_path, monkeypatch):
    module = load_module()
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_STATE_FILE_ENV, str(tmp_path / "poll-alert.json"))
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, str(tmp_path / "poll-alert-fallback.json"))
    for key in list(module.os.environ):
        if key.startswith("CAMPAIGN_REVERSE_CHECK_READER_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        module,
        "_write_request_poll_alert_state",
        lambda *args: (_ for _ in ()).throw(OSError("all state paths unavailable")),
    )
    alerts = []
    monkeypatch.setattr(module, "telegram_failure", lambda message: alerts.append(message) or True)

    assert module.main(["--consume-drill-requests"]) == 1
    assert len(alerts) == 1
    assert "FAILED" in alerts[0]


def test_request_poll_failure_alert_backoff_grows_and_caps(tmp_path, monkeypatch):
    module = load_module()
    state_path = tmp_path / "poll-alert.json"
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_STATE_FILE_ENV, str(state_path))
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, str(tmp_path / "poll-alert-fallback.json"))
    error = RuntimeError("reverse-check drill request read failed: transient database detail")
    now = datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)

    for expected_backoff in (300, 600, 1200, 2400, 3600, 3600):
        assert module.claim_request_poll_failure_notification(error, now)
        assert module.json.loads(state_path.read_text())["backoff_seconds"] == expected_backoff
        now += timedelta(seconds=expected_backoff)


def test_request_poll_reader_db_failure_pages_once_then_exits_nonzero(tmp_path, monkeypatch):
    module = load_module()
    for key, value in {"HOST": "127.0.0.1", "PORT": "5432", "DB": "fixture", "USER": "reader", "PASSWORD": "secret"}.items():
        monkeypatch.setenv(f"CAMPAIGN_REVERSE_CHECK_READER_{key}", value)
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_STATE_FILE_ENV, str(tmp_path / "poll-alert.json"))
    monkeypatch.setenv(module.REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, str(tmp_path / "poll-alert-fallback.json"))
    failures = iter(("connection refused attempt=1", "connection refused attempt=2"))
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: type("Result", (), {"returncode": 1, "stderr": next(failures), "stdout": ""})(),
    )
    alerts = []
    monkeypatch.setattr(module, "telegram_failure", lambda message: alerts.append(message) or True)

    assert module.main(["--consume-drill-requests"]) == 1
    assert module.main(["--consume-drill-requests"]) == 1
    assert len(alerts) == 1
    assert "connection refused" in alerts[0]


def test_drill_receipt_payload_carries_only_explicit_independent_handshake_token(monkeypatch):
    module = load_module()
    captured = []
    monkeypatch.setattr(module, "database_connection", lambda kind: ({"connection": kind}, ["psql"]))
    def run(command, **kwargs):
        captured.append({**kwargs, "command": command})
        receipt_hash = next(arg.split("=", 1)[1] for arg in command if arg.startswith("receipt_hash="))
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": receipt_hash + "\n"})()
    monkeypatch.setattr(module.subprocess, "run", run)
    module.append_receipt("healthy", 1, [], {"base": True}, "server-session-token")
    assert '"activation_drill_session_token":"server-session-token"' in " ".join(captured[0]["command"])
    assert [call["env"]["connection"] for call in captured] == ["WRITER", "READER"]


@pytest.mark.parametrize("returncode,stdout", [(0, ""), (0, "wrong-hash"), (1, "")])
def test_receipt_append_requires_reader_confirmation(monkeypatch, returncode, stdout):
    module = load_module()
    monkeypatch.setattr(module, "database_connection", lambda kind: ({"connection": kind}, ["psql"]))
    def run(command, **kwargs):
        reading = kwargs["env"]["connection"] == "READER"
        return type("Result", (), {"returncode": returncode if reading else 0,
                                    "stdout": stdout, "stderr": "fixture failure"})()
    monkeypatch.setattr(module.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="receipt verification failed"):
        module.append_receipt("healthy", None, [], {})


# ── #1100 AC-7: activation transitions must carry the evidence/SLO snapshot ──────────
# The DB constrains `evidence` only to `jsonb_typeof(evidence) = 'object'`, so '{}' is a
# legal authority-change receipt. This is the independent half of the contract: it grades
# what was actually persisted, so a caller that bypasses the CLI is still caught.


def test_activation_check_passes_when_every_recent_transition_carries_required_evidence():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = activation_check(module, healthy_payload(now.isoformat()), now)
    assert check["ok"] is True
    assert check["blocking"] is True
    assert check["evidence"]["reason"] == "ok"
    assert check["evidence"]["offending_count"] == 0
    # The grandfathered backlog is reported, never silently dropped.
    assert check["evidence"]["legacy_transitions_excluded"] == 10


def test_activation_check_names_the_transition_missing_the_slo_snapshot():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    # The exact shape of the five rollback rows on prod: no states_before, no slo_snapshot.
    payload["activation"]["transitions"] = [{
        "id": 12, "mode": "controller_bounded_write",
        "evidence_keys": ["captured_at", "drill", "git_head"],
        "captured_at": "2026-08-09T14:39:47+00:00", "captured_at_type": "string",
    }]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "transition_evidence_incomplete"
    assert check["evidence"]["offending_transitions"] == [
        {"id": 12, "mode": "controller_bounded_write",
         "missing": ["missing:states_before", "missing:campaign_health", "missing:slo_snapshot"]},
    ]


def test_activation_check_rejects_an_empty_evidence_object():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [{"id": 13, "mode": "auto_file", "evidence_keys": []}]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert check["evidence"]["offending_transitions"][0]["missing"] == [
        f"missing:{key}" for key in module.ACTIVATION_EVIDENCE_REQUIRED_KEYS
    ]


def test_activation_check_fails_closed_when_the_feeder_payload_is_absent():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    del payload["activation"]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "activation_payload_missing"


def test_activation_check_treats_unreadable_evidence_keys_as_a_violation():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [{"id": 14, "mode": "auto_file", "evidence_keys": "captured_at"}]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert check["evidence"]["offending_transitions"][0]["missing"][0] == "evidence_keys_unreadable"


def test_activation_check_is_vacuously_ok_only_when_no_post_contract_transition_exists():
    """An empty inspected set is a legitimate pass — but it must SAY the set was empty,
    so 'zero violations' can never be read as 'the contract is being met'."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = []
    payload["activation"]["inspected_count"] = 0
    payload["activation"]["post_contract_count"] = 0
    check = activation_check(module, payload, now)
    assert check["ok"] is True
    assert check["evidence"]["inspected_count"] == 0


def test_activation_check_fails_closed_when_the_sample_does_not_cover_the_population():
    """A bounded sample cannot support a "no violations" verdict. An incomplete
    transition older than the sample window would otherwise be invisible and the
    check would read green — the exact silent-cap shape this surface exists to catch."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["post_contract_count"] = 700  # 500-row LIMIT truncated the sample
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "transition_sample_truncated"
    assert check["evidence"]["post_contract_count"] == 700


def test_activation_check_fails_closed_when_the_population_count_is_unreadable():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    del payload["activation"]["post_contract_count"]
    assert activation_check(module, payload, now)["reason" if False else "ok"] is False


def test_activation_check_reports_real_violations_ahead_of_truncation():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["post_contract_count"] = 700
    payload["activation"]["transitions"] = [{"id": 9, "mode": "auto_file", "evidence_keys": []}]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "transition_evidence_incomplete"


def test_activation_check_rejects_a_forged_green_slo_snapshot_by_value():
    """The independent half must grade VALUES. A bypass writer that spells all four key
    names and stores `{available:true, reason:'ok'}` claims SLO health with no receipt."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(
        slo_snapshot={"available": True, "reason": "ok"},
    )]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert check["evidence"]["offending_transitions"][0]["missing"] == [
        "slo_snapshot_source_unrecognised", "slo_snapshot_missing_receipt_id",
        "slo_snapshot_missing_run_at", "slo_snapshot_missing_failing_checks",
        "slo_snapshot_run_at_mismatch", "slo_snapshot_status_mismatch",
        "slo_snapshot_failing_checks_mismatch",
        "arm_on_unhealthy_slo_evidence_unacknowledged",
    ]


def test_activation_check_accepts_an_honest_unavailable_snapshot_on_a_disarm():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(
        previous_enabled=True, new_enabled=False, states_before_mode_enabled=True,
        slo_snapshot={"available": False, "reason": "reverse_check_receipt_stale",
                      "source": "evidence_velocity_campaign_reverse_check_results"},
    )]
    assert activation_check(module, payload, now)["ok"] is True


def test_activation_check_rejects_junk_values_behind_correct_key_names():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    for override, expected in (
        ({"captured_at_type": "boolean", "captured_at": None}, "captured_at_not_timestamp"),
        ({"captured_at": "someday"}, "captured_at_not_timestamp"),
        ({"campaign_health_type": "string"}, "campaign_health_not_object_or_null"),
        ({"states_before_type": "string"}, "states_before_not_array"),
        ({"states_before_length": 10, "states_before_modes": []}, "states_before_incomplete"),
        ({"states_before_length": 11}, "states_before_incomplete"),
        ({"slo_snapshot": "healthy"}, "slo_snapshot_not_object"),
    ):
        payload = healthy_payload(now.isoformat())
        payload["activation"]["transitions"] = [complete_transition(**override)]
        check = activation_check(module, payload, now)
        assert check["ok"] is False, override
        assert expected in check["evidence"]["offending_transitions"][0]["missing"], override


def test_activation_check_rejects_a_duplicated_mode_in_states_before():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(
        states_before_modes=["catalog_report_only"] * 10,
    )]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "states_before_incomplete" in check["evidence"]["offending_transitions"][0]["missing"]


def test_activation_check_rejects_a_snapshot_naming_a_receipt_that_does_not_exist():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(slo_receipt=None)]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "slo_snapshot_receipt_not_found" in check["evidence"]["offending_transitions"][0]["missing"]


def test_activation_check_rejects_a_snapshot_that_contradicts_its_own_receipt():
    """Every provenance field is writer-supplied. Each is checked against the producer row."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    for receipt_override, expected in (
        ({"run_at": "2026-08-10T09:00:00+00:00"}, "slo_snapshot_run_at_mismatch"),
        ({"status": "degraded"}, "slo_snapshot_status_mismatch"),
        ({"failing_checks": ["ledger_counters_zero"]}, "slo_snapshot_failing_checks_mismatch"),
    ):
        payload = healthy_payload(now.isoformat())
        receipt = {"id": 8, "run_at": "2026-08-10T13:00:00+00:00", "status": "healthy", "failing_checks": []}
        receipt.update(receipt_override)
        payload["activation"]["transitions"] = [complete_transition(slo_receipt=receipt)]
        check = activation_check(module, payload, now)
        assert check["ok"] is False, receipt_override
        assert expected in check["evidence"]["offending_transitions"][0]["missing"], receipt_override


def test_activation_check_does_not_demand_a_receipt_join_for_an_unavailable_snapshot():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(
        previous_enabled=True, new_enabled=False, states_before_mode_enabled=True,
        slo_snapshot={"available": False, "reason": "no_reverse_check_receipt"}, slo_receipt=None,
    )]
    assert activation_check(module, payload, now)["ok"] is True


DEAD_SLO = {"available": False, "reason": "reverse_check_receipt_stale"}


def test_persisted_arm_on_unavailable_slo_evidence_needs_an_acknowledgement():
    """The independent half mirrors the writer-side asymmetry, or a bypass writer simply
    persists an arm with an honest-looking 'evidence was unavailable' and walks."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(slo_snapshot=DEAD_SLO, slo_receipt=None)]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "arm_on_unhealthy_slo_evidence_unacknowledged" in check["evidence"]["offending_transitions"][0]["missing"]


def test_persisted_arm_with_an_attributable_acknowledgement_is_accepted():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(
        slo_snapshot={**DEAD_SLO, "acknowledged": {
            "actor": "jdrolls", "reason": "staged drill",
            "blockers": ["slo_snapshot_unavailable:reverse_check_receipt_stale"]}},
        slo_receipt=None,
    )]
    assert activation_check(module, payload, now)["ok"] is True


def test_persisted_arm_acknowledgement_must_name_an_actor_and_a_reason():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    for acknowledged in ({"actor": "", "reason": "drill"}, {"actor": "jdrolls", "reason": "  "}, {"reason": "drill"}):
        payload = healthy_payload(now.isoformat())
        payload["activation"]["transitions"] = [complete_transition(
            slo_snapshot={**DEAD_SLO, "acknowledged": acknowledged}, slo_receipt=None,
        )]
        check = activation_check(module, payload, now)
        assert check["ok"] is False, acknowledged
        assert "arm_acknowledgement_unattributable" in check["evidence"]["offending_transitions"][0]["missing"]


def test_persisted_disarm_on_dead_slo_evidence_is_never_faulted():
    """Negative control on the persisted side: the same evidence that condemns an arm
    must leave a disarm clean, or the check re-creates the un-rollbackable failure mode."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(
        previous_enabled=True, new_enabled=False, states_before_mode_enabled=True,
        slo_snapshot=DEAD_SLO, slo_receipt=None,
    )]
    assert activation_check(module, payload, now)["ok"] is True


def test_persisted_arm_with_a_failing_blocking_check_needs_an_acknowledgement():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    transition = complete_transition()
    transition["slo_snapshot"] = {**transition["slo_snapshot"], "failing_checks": ["ledger_counters_zero"]}
    transition["slo_receipt"] = {**transition["slo_receipt"], "failing_checks": ["ledger_counters_zero"]}
    payload["activation"]["transitions"] = [transition]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "arm_on_unhealthy_slo_evidence_unacknowledged" in check["evidence"]["offending_transitions"][0]["missing"]


def test_states_before_must_agree_with_the_ledger_previous_enabled_column():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    # Claims the mode was already enabled while the ledger column says it was not.
    payload["activation"]["transitions"] = [complete_transition(states_before_mode_enabled=True)]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "states_before_contradicts_previous_enabled" in check["evidence"]["offending_transitions"][0]["missing"]


def test_states_before_missing_the_transitioned_mode_contradicts_the_ledger():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["activation"]["transitions"] = [complete_transition(states_before_mode_enabled=None)]
    assert activation_check(module, payload, now)["ok"] is False


def test_persisted_arm_on_a_degraded_receipt_needs_an_acknowledgement():
    """`available:true, status:'degraded', failing_checks:[]` is an arm the writer gate
    refuses. The persisted grader must refuse it too, or the mirror has a hole."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    transition = complete_transition()
    transition["slo_snapshot"] = {**transition["slo_snapshot"], "status": "degraded"}
    transition["slo_receipt"] = {**transition["slo_receipt"], "status": "degraded"}
    payload["activation"]["transitions"] = [transition]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "arm_on_unhealthy_slo_evidence_unacknowledged" in check["evidence"]["offending_transitions"][0]["missing"]


def test_persisted_acknowledgement_must_name_the_blockers_it_overrode():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    for acknowledged in ({"actor": "jdrolls", "reason": "drill"},
                         {"actor": "jdrolls", "reason": "drill", "blockers": []},
                         {"actor": "jdrolls", "reason": "drill", "blockers": "stale"}):
        payload = healthy_payload(now.isoformat())
        payload["activation"]["transitions"] = [complete_transition(
            slo_snapshot={**DEAD_SLO, "acknowledged": acknowledged}, slo_receipt=None)]
        check = activation_check(module, payload, now)
        assert check["ok"] is False, acknowledged
        assert "arm_acknowledgement_names_no_blockers" in check["evidence"]["offending_transitions"][0]["missing"]


def test_persisted_green_snapshot_must_cite_a_receipt_that_was_fresh_AT_CAPTURE():
    """Freshness is judged against the capture moment, so correct history is never
    faulted — but a writer citing a year-old receipt as green evidence is."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    stale_run_at = "2026-07-01T13:00:00+00:00"
    transition = complete_transition()
    transition["slo_snapshot"] = {**transition["slo_snapshot"], "run_at": stale_run_at}
    transition["slo_receipt"] = {**transition["slo_receipt"], "run_at": stale_run_at}
    payload["activation"]["transitions"] = [transition]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "slo_snapshot_receipt_stale_at_capture" in check["evidence"]["offending_transitions"][0]["missing"]


def test_persisted_green_snapshot_rejects_a_receipt_that_ran_after_the_capture():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    future = "2026-08-10T20:00:00+00:00"
    transition = complete_transition()
    transition["slo_snapshot"] = {**transition["slo_snapshot"], "run_at": future}
    transition["slo_receipt"] = {**transition["slo_receipt"], "run_at": future}
    payload["activation"]["transitions"] = [transition]
    check = activation_check(module, payload, now)
    assert check["ok"] is False
    assert "slo_snapshot_receipt_ran_after_capture" in check["evidence"]["offending_transitions"][0]["missing"]


def test_an_old_but_correctly_captured_transition_is_never_retroactively_faulted():
    module = load_module()
    now = datetime(2026, 9, 30, 15, 0, tzinfo=timezone.utc)  # weeks later
    payload = healthy_payload("2026-09-30T15:00:00+00:00")
    assert activation_check(module, payload, now)["ok"] is True


# --- #1100 AC-6 scheduler half: declared timer ownership vs real systemd state ----
# Every other reverse check reads the database and therefore only sees producers that
# RAN. A producer whose timer was never enabled writes nothing, so its absence is
# invisible to them. These pin the guards that keep that verdict non-vacuous.


def test_every_declared_timer_enabled_passes_the_scheduler_check():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler())
    assert check["ok"] is True
    assert check["evidence"]["reason"] == "ok"
    assert check["blocking"] is True


def test_a_disabled_declared_timer_fails_and_is_named():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler(units=[
        {"unit": "ralph-nightly-batch.timer", "state": "enabled"},
        {"unit": "ralph-campaign-reverse-checks.timer", "state": "disabled"},
    ]))
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "declared_timer_not_enabled"
    assert check["evidence"]["offending_count"] == 1
    assert check["evidence"]["offending_units"] == [
        {"unit": "ralph-campaign-reverse-checks.timer", "state": "disabled"}
    ]


def test_a_never_installed_declared_timer_fails():
    """The live 2026-08-10 case: ralph-timer-smoke-audit.timer, the fleet's own
    dark-timer detector, declared `both` and installed on neither box."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    for dark_state in ("not-found", "masked", "linked", ""):
        check = scheduler_check(module, now, healthy_scheduler(units=[
            {"unit": "ralph-timer-smoke-audit.timer", "state": dark_state},
        ]))
        assert check["ok"] is False, dark_state
        assert check["evidence"]["reason"] == "declared_timer_not_enabled"


def test_the_scheduler_check_grades_states_not_declared_names():
    """A grader that only checked the declared units were PRESENT in the probe would
    pass this: every name is there, and not one of them is scheduled."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler(units=[
        {"unit": "ralph-nightly-batch.timer", "state": "disabled"},
        {"unit": "ralph-campaign-reverse-checks.timer", "state": "disabled"},
    ]))
    assert check["ok"] is False
    assert check["evidence"]["offending_count"] == 2


def test_an_absent_scheduler_probe_fails_closed():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    for absent in (None, [], "ok", 0):
        check = scheduler_check(module, now, absent)
        assert check["ok"] is False, absent
        assert check["evidence"]["reason"] == "scheduler_probe_absent"
        assert check["evidence"]["box"] is None


def test_an_unavailable_probe_propagates_its_named_reason():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    for reason in ("box_unresolved", "systemctl_unavailable", "units_manifest_unreadable"):
        check = scheduler_check(module, now, {
            "scope": "box_local", "box": None, "declared_count": 0,
            "units": [], "available": False, "reason": reason,
        })
        assert check["ok"] is False, reason
        assert check["evidence"]["reason"] == reason


def test_an_empty_declared_set_is_red_not_vacuously_green():
    """The empty-input-set shape, seven prior instances on this issue. Zero declared
    timers means zero offenders, which must never read as a fully-scheduled box."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler(units=[], declared_count=0))
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "no_declared_timers_for_box"


def test_a_truncated_probe_cannot_support_a_no_offender_verdict():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler(
        units=[{"unit": "ralph-nightly-batch.timer", "state": "enabled"}],
        declared_count=13,
    ))
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "enablement_probe_incomplete"


def test_an_unreadable_probe_row_is_an_offender():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler(units=[
        {"unit": "ralph-nightly-batch.timer"},                 # no state at all
        {"unit": "", "state": "enabled"},                       # no unit name
        {"state": "enabled"},                                   # not even a unit key
        {"unit": "ralph-firm-score.timer", "state": True},      # non-string state
    ]))
    assert check["ok"] is False
    assert check["evidence"]["offending_count"] == 4


def test_an_unresolved_box_is_red_even_when_the_probe_claims_available():
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler(box="jarvis"))
    assert check["ok"] is False
    assert check["evidence"]["reason"] == "box_unresolved"


def test_the_verdict_names_the_box_it_does_not_cover():
    """A box-local sample must never read as a fleet verdict."""
    module = load_module()
    now = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
    check = scheduler_check(module, now, healthy_scheduler(box="discovery"))
    assert check["evidence"]["scope"] == "box_local"
    assert check["evidence"]["box"] == "discovery"
    assert check["evidence"]["ungraded_boxes"] == ["live"]


# --- ownership parsing against the REAL manifest ---------------------------------


def test_declared_timers_come_from_the_real_units_manifest():
    module = load_module()
    manifest = Path(__file__).resolve().parents[1] / "systemd" / "UNITS_MANIFEST.tsv"
    discovery = module.read_declared_timers(str(manifest), "discovery")
    live = module.read_declared_timers(str(manifest), "live")

    # `both` rows are owed by each box independently.
    assert "ralph-timer-smoke-audit.timer" in discovery
    assert "ralph-timer-smoke-audit.timer" in live
    # this issue's own producer is declared on discovery, not live
    assert "ralph-campaign-reverse-checks.timer" in discovery
    assert "ralph-campaign-reverse-checks.timer" not in live
    # `none` rows ship deliberately inert and are owed by neither box
    for box_units in (discovery, live):
        assert "ralph-copy-path-canary.timer" not in box_units
        assert "ralph-repeat-alert-killer.timer" not in box_units
        # system:* units are installed by hand at system scope; `systemctl --user`
        # cannot see them, so grading them here would be permanently red
        assert "ralph-live-heartbeat.timer" not in box_units
        assert "cloudflared.service" not in box_units
        # a timer-less service row is not a timer
        assert "ralph-engine-onfailure.service" not in box_units
        assert all(unit.endswith(".timer") for unit in box_units)
    assert discovery and live


def test_a_missing_manifest_fails_closed_rather_than_reporting_no_offenders():
    module = load_module()
    try:
        module.read_declared_timers("/nonexistent/UNITS_MANIFEST.tsv", "discovery")
    except OSError:
        pass
    else:
        raise AssertionError("a missing manifest must raise, not return an empty set")


def test_the_probe_fails_closed_when_the_box_cannot_be_resolved(monkeypatch):
    module = load_module()
    monkeypatch.setattr(module, "resolve_box", lambda: None)
    probe = module.probe_scheduler_enablement()
    assert probe["available"] is False
    assert probe["reason"] == "box_unresolved"
    assert module.scheduler_enablement_gaps(probe)[0] == "box_unresolved"


def test_a_manifest_row_that_could_inject_a_systemctl_flag_is_an_offender():
    """Unit names reach systemctl as argv, so the risk is ARGUMENT injection, not shell
    injection: a row beginning with `-` would be parsed as a flag, and the probe would
    report a state for something it never asked about. Such a row must be graded, not
    skipped — skipping it would shrink the declared set and trip the truncation guard
    instead of naming the real problem."""
    module = load_module()
    for name in ("-x.timer", "--now", "x.service", "", "; rm -rf /.timer", ".timer"):
        assert not module.UNIT_NAME_PATTERN.match(name), name
    for name in ("ralph-ft-funnel.timer", "forward-test-bench-refresh.timer",
                 "a@b.timer", "ok_1.timer"):
        assert module.UNIT_NAME_PATTERN.match(name), name


def test_every_real_manifest_timer_passes_the_unit_name_guard():
    """The guard must not reject a legitimate declared unit — that would turn a healthy
    box permanently red."""
    module = load_module()
    manifest = Path(__file__).resolve().parents[1] / "systemd" / "UNITS_MANIFEST.tsv"
    for box in ("discovery", "live"):
        for unit in module.read_declared_timers(str(manifest), box):
            assert module.UNIT_NAME_PATTERN.match(unit), unit


def _write_manifest(tmp_path, rows):
    path = tmp_path / "UNITS_MANIFEST.tsv"
    path.write_text("# header comment\n\n" + "".join(rows), encoding="utf-8")
    return str(path)


def test_a_row_that_cannot_be_parsed_fails_the_probe_instead_of_shrinking_it(tmp_path):
    """The fail-OPEN this closes: a skipped row shrinks `declared`, and because
    declared_count is derived from that same set, the truncation guard cannot fire.
    One un-parseable row for a DISABLED timer would then produce a fully green verdict.
    """
    module = load_module()
    good = "ralph-nightly-batch.timer\tdiscovery\tnightly batch\n"
    for bad in (
        "ralph-firm-score.timer discovery spaces not tabs\n",   # lost its tab
        "ralph-firm-score.timer\t\treason but no box\n",         # empty box field
        "ralph-firm-score.timer\n",                              # no box field at all
        "ralph-firm-score.timer\tdiscovery-ish\ttypo in box\n",   # outside the vocabulary
    ):
        path = _write_manifest(tmp_path, [good, bad])
        try:
            module.read_declared_timers(path, "discovery")
        except module.ManifestRowError:
            pass
        else:
            raise AssertionError(f"expected ManifestRowError for {bad!r}")


def test_an_unparseable_manifest_makes_the_check_red_with_its_own_reason(tmp_path, monkeypatch):
    module = load_module()
    path = _write_manifest(tmp_path, ["ralph-firm-score.timer discovery no tabs\n"])
    monkeypatch.setattr(module, "resolve_box", lambda: "discovery")
    probe = module.probe_scheduler_enablement(manifest_path=path)
    assert probe["available"] is False
    assert probe["reason"] == "units_manifest_unparseable"
    assert module.scheduler_enablement_gaps(probe)[0] == "units_manifest_unparseable"


def test_the_whole_real_manifest_parses_with_no_row_rejected():
    """The guard must not reject the real file — that would take the check permanently
    red on both boxes, which is the hardcoded-red shape."""
    module = load_module()
    manifest = Path(__file__).resolve().parents[1] / "systemd" / "UNITS_MANIFEST.tsv"
    for box in ("discovery", "live"):
        units = module.read_declared_timers(str(manifest), box)
        assert units, box


def test_capacity_cold_spares_do_not_count_as_enabled_dispatch_load():
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["capacity"]["active_bench_accounts"] = 160
    check = next(c for c in module.evaluate_checks(payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion())
                 if c["id"] == "configured_capacity_within_measured_safe_ceiling")
    assert check["ok"]
    assert check["evidence"]["occupied_active_bench_seats"] == 2


@pytest.mark.parametrize("demand", [None, True, -1, 1.5, "2"])
def test_capacity_invalid_enabled_count_fails_closed(demand):
    module = load_module()
    now = datetime(2026, 7, 18, 15, 0, tzinfo=timezone.utc)
    payload = healthy_payload(now.isoformat())
    payload["capacity"]["occupied_active_bench_seats"] = demand
    check = next(c for c in module.evaluate_checks(payload, ["SimRalph-1", "SimRalph-2"], now, no_promotion())
                 if c["id"] == "configured_capacity_within_measured_safe_ceiling")
    assert not check["ok"]
    assert check["evidence"]["reason"] == "enabled_capacity_unavailable"
