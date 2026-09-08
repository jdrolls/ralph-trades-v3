#!/usr/bin/env python3.11
"""Independent, append-only #1100 campaign reverse-check producer.

This is deliberately separate from the request-time campaign projection.  It
observes the persisted controller/freshness/action ledger and independently
checks the active SimRalph account namespace against CrossTrade and NT account
snapshot evidence.  Its sole database write is one immutable receipt row.

The #1097 slice-4 exact-artifact/canary-first verifier is a blocking campaign
reverse check. Absence is acceptable only when no canary promotion exists;
once a promotion receipt exists, missing or degraded deploy evidence fails.

One check does NOT read the database: `declared_timers_enabled_on_this_box`
compares scripts/systemd/UNITS_MANIFEST.tsv's declared timer ownership against
each timer's real `systemctl --user is-enabled` state on the box this producer is
running on. Everything else here can only observe a producer that RAN, so none of
them can see a producer that was never scheduled at all.

Two limits, stated because a watchdog that overstates its coverage is worse than
one that admits a gap:

  * It is BOX-LOCAL, and says so in its evidence (`scope`, `box`, `ungraded_boxes`).
    ralph-discovery cannot reach ralph-live over ssh, so this verdict never claims
    fleet coverage. Fleet-wide coverage is ralph-timer-smoke-audit's job.
  * It CANNOT see its own timer being disabled. Disabling
    ralph-campaign-reverse-checks.timer stops this process from running at all, so
    no receipt is written and no alert fires — the classic watchdog blind spot, and
    the reason the #1421 detector must exist as a separate unit. What covers this
    case is external and already in place: the activation control plane treats a
    receipt older than MAX_SLO_SNAPSHOT_AGE_HOURS (26h) as `available:false` and
    refuses to ARM on it (#1420, #1528), while always permitting a disarm. So this
    producer going dark blocks authority escalation rather than passing silently.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(__file__))
from notify import notify

MAX_FRESHNESS_HOURS = 26
EXPECTED_PRODUCERS = {"catalog", "archetype_verifier", "seat_evidence"}

# #1100 AC-6, scheduler half. Every other check here reads the DATABASE, so it can
# only observe a producer that ran. None of them can see a producer whose timer was
# never enabled — that producer writes nothing, and "no row" is indistinguishable
# from "no work to do" for anything that is not already expected in a fixed set.
# scripts/systemd/UNITS_MANIFEST.tsv is the declared ownership source of truth, but
# autodeploy only reconciles it for unit files that CHANGED in the deployed merge
# (deploy_systemd_units -> changed_unit_files), so a row added or a timer disabled
# afterwards is never re-applied. Declared ownership was therefore aspirational.
# Measured on ralph-discovery 2026-08-10: 5 of 13 declared timers were not enabled,
# including this producer's own timer and ralph-timer-smoke-audit.timer — the fleet's
# dark-timer detector, dark on both boxes, which is why nothing noticed for weeks.
UNITS_MANIFEST_RELPATH = os.path.join("systemd", "UNITS_MANIFEST.tsv")
# A `both` row must be enabled on the box being graded, same as its own box's rows.
MANIFEST_BOXES_FOR = {"discovery": ("discovery", "both"), "live": ("live", "both")}
# systemctl's own word for a healthy enabled unit. Graded as a VALUE, never inferred
# from the unit's presence in the manifest: an earlier review round on this issue
# caught a check grading key NAMES rather than states, which catches nothing.
ENABLED_STATE = "enabled"
# Unit names reach `systemctl` as argv, so shell injection is not the risk — argument
# injection is. A manifest row beginning with `-` would be parsed as a systemctl FLAG
# rather than a unit, and the probe would report a state for something it never asked
# about. Anything not matching is graded as an offender, never skipped.
UNIT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]*\.timer$")
# The manifest header's full box vocabulary. An unrecognised token is a manifest the
# deploy plane and this checker would read DIFFERENTLY, so it fails the probe closed
# rather than being skipped into a silently smaller declared set.
MANIFEST_BOX_VOCABULARY = frozenset(
    {"discovery", "live", "both", "none", "system:live", "system:discovery"}
)


class ManifestRowError(ValueError):
    """A non-comment UNITS_MANIFEST.tsv row that could not be parsed."""

PRODUCER_VERSION = "campaign-reverse-check/v1"
# The 15-second unattended request poll must report a dead reader, but an
# absent credential file or unavailable database is one persistent incident,
# not 240 CRITICAL pages per hour. This state exists only for that poll path;
# daily reverse checks retain their immediate alert behavior.
REQUEST_POLL_ALERT_STATE_FILE_ENV = "CAMPAIGN_REVERSE_CHECK_REQUEST_POLL_STATE_FILE"
REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV = "CAMPAIGN_REVERSE_CHECK_REQUEST_POLL_FALLBACK_STATE_FILE"
REQUEST_POLL_ALERT_INITIAL_BACKOFF_SECONDS = 300
REQUEST_POLL_ALERT_MAX_BACKOFF_SECONDS = 3600

# #1100 AC-7 — mirrors ACTIVATION_EVIDENCE_REQUIRED_KEYS in
# scripts/campaign_activation_controls.ts. The CLI validates its own writes; this is the
# independent half, so a caller that bypasses the CLI (a drill, a psql one-liner, a future
# producer) cannot record an authority change with an empty evidence payload unnoticed.
ACTIVATION_EVIDENCE_REQUIRED_KEYS = ("captured_at", "states_before", "campaign_health", "slo_snapshot")
ACTIVATION_EVIDENCE_CONTRACT_SINCE = "2026-08-10T00:00:00Z"
# `transitioned_at` alone is evadable: a bypass writer doing a raw INSERT can backdate
# itself out of the window. `id` is a bigserial on an append-only, trigger-immutable
# table, so anchoring the carve-out to the known legacy high-water mark as WELL as the
# timestamp means a backdated row still gets graded.
ACTIVATION_EVIDENCE_LEGACY_MAX_ID = 10
SLO_SNAPSHOT_SOURCE = "evidence_velocity_campaign_reverse_check_results"
# Mirrors CAMPAIGN_ACTIVATION_MODES. Deliberately restated rather than imported: this
# producer is the INDEPENDENT half, and a check that trusts the writer's own definition
# of a valid payload cannot catch the writer.
ACTIVATION_MODES = (
    "catalog_report_only", "controller_observe_only", "controller_bounded_write",
    "controller_full_campaign", "remediation_judge_observe_only", "auto_file",
    "auto_patch_draft_pr", "auto_merge_classifier_infra", "auto_merge_sim_canary_executor",
    "full_automatic_rollout",
)


def activation_evidence_gaps(transition: dict[str, Any]) -> list[str]:
    """Grade a persisted transition against the evidence contract by VALUE, not by key
    name. Mirrors activationEvidenceGaps in scripts/campaign_activation_controls.ts."""
    keys = transition.get("evidence_keys")
    if not isinstance(keys, list):
        return ["evidence_keys_unreadable", *[f"missing:{key}" for key in ACTIVATION_EVIDENCE_REQUIRED_KEYS]]
    gaps = [f"missing:{key}" for key in ACTIVATION_EVIDENCE_REQUIRED_KEYS if key not in keys]

    if "captured_at" in keys and (transition.get("captured_at_type") != "string"
                                  or parse_timestamp(transition.get("captured_at")) is None):
        gaps.append("captured_at_not_timestamp")

    if "campaign_health" in keys and transition.get("campaign_health_type") not in ("object", "null"):
        gaps.append("campaign_health_not_object_or_null")

    if "states_before" in keys:
        modes = transition.get("states_before_modes")
        length = transition.get("states_before_length")
        if transition.get("states_before_type") != "array":
            gaps.append("states_before_not_array")
        elif (not isinstance(modes, list) or not isinstance(length, int) or isinstance(length, bool)
              or length != len(ACTIVATION_MODES) or len(modes) != len(ACTIVATION_MODES)
              or set(modes) != set(ACTIVATION_MODES)):
            gaps.append("states_before_incomplete")

    if "slo_snapshot" in keys:
        snapshot = transition.get("slo_snapshot")
        if not isinstance(snapshot, dict):
            gaps.append("slo_snapshot_not_object")
        else:
            if not isinstance(snapshot.get("available"), bool):
                gaps.append("slo_snapshot_missing_available")
            if not isinstance(snapshot.get("reason"), str) or not snapshot.get("reason"):
                gaps.append("slo_snapshot_missing_reason")
            # Provenance is demanded only of a GREEN snapshot; an honest "unavailable"
            # one is exactly what a disarm during a dead producer must be able to record.
            if snapshot.get("available") is True:
                if snapshot.get("source") != SLO_SNAPSHOT_SOURCE:
                    gaps.append("slo_snapshot_source_unrecognised")
                receipt_id = snapshot.get("receipt_id")
                if not isinstance(receipt_id, int) or isinstance(receipt_id, bool) or receipt_id < 1:
                    gaps.append("slo_snapshot_missing_receipt_id")
                if parse_timestamp(snapshot.get("run_at")) is None:
                    gaps.append("slo_snapshot_missing_run_at")
                if not isinstance(snapshot.get("failing_checks"), list):
                    gaps.append("slo_snapshot_missing_failing_checks")
                gaps.extend(_slo_receipt_gaps(snapshot, transition.get("slo_receipt"), transition.get("captured_at")))
            gaps.extend(_arm_evidence_gaps(transition, snapshot))

    # The previous-state snapshot must agree with the ledger column for the mode being
    # transitioned. Mode COVERAGE without value agreement lets a receipt claim a complete
    # prior state while recording a false one.
    if "states_before" in keys and isinstance(transition.get("previous_enabled"), bool):
        recorded = transition.get("states_before_mode_enabled")
        if recorded is not transition.get("previous_enabled"):
            gaps.append("states_before_contradicts_previous_enabled")
    return gaps


def _arm_evidence_gaps(transition: dict[str, Any], snapshot: object) -> list[str]:
    """Mirrors evaluateEvidenceGate's asymmetry on the persisted side. A DISARM records
    whatever the SLOs looked like and is never faulted — blocking the authority-reducing
    direction is the failure mode the gate exists to avoid. An ARM on unavailable or
    failing evidence is legitimate only with an attributable acknowledgement."""
    is_arm = transition.get("previous_enabled") is False and transition.get("new_enabled") is True
    if not is_arm or not isinstance(snapshot, dict):
        return []
    # Parity with sloSnapshotBlockers: unavailable, ANY failing blocking check, or a
    # non-healthy receipt status. Omitting the status test let a bypass writer persist
    # `available:true, status:'degraded', failing_checks:[]` — an arm the writer gate
    # would have refused.
    blocked = (snapshot.get("available") is not True
               or bool(snapshot.get("failing_checks"))
               or snapshot.get("status") != "healthy")
    if not blocked:
        return []
    acknowledged = snapshot.get("acknowledged")
    if not isinstance(acknowledged, dict):
        return ["arm_on_unhealthy_slo_evidence_unacknowledged"]
    actor = acknowledged.get("actor")
    reason = acknowledged.get("reason")
    if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
        return ["arm_acknowledgement_unattributable"]
    # An override that does not say WHAT it overrode is not an audit record.
    if not isinstance(acknowledged.get("blockers"), list) or not acknowledged.get("blockers"):
        return ["arm_acknowledgement_names_no_blockers"]
    return []


def _slo_receipt_gaps(snapshot: dict[str, Any], receipt: object, captured_at: object = None) -> list[str]:
    """A green snapshot asserts a receipt id, run time, status and failing-check set.
    Every one of those is writer-supplied, so each is checked against the producer's own
    row. Without this join the provenance fields are decoration a forger simply fills in."""
    if not isinstance(receipt, dict):
        return ["slo_snapshot_receipt_not_found"]
    gaps: list[str] = []
    claimed_run_at = parse_timestamp(snapshot.get("run_at"))
    actual_run_at = parse_timestamp(receipt.get("run_at"))
    if claimed_run_at is None or actual_run_at is None or claimed_run_at != actual_run_at:
        gaps.append("slo_snapshot_run_at_mismatch")
    if snapshot.get("status") != receipt.get("status"):
        gaps.append("slo_snapshot_status_mismatch")
    claimed = snapshot.get("failing_checks")
    actual = receipt.get("failing_checks")
    if not isinstance(claimed, list) or not isinstance(actual, list) or sorted(map(str, claimed)) != sorted(map(str, actual)):
        gaps.append("slo_snapshot_failing_checks_mismatch")
    # Freshness is revalidated against the moment of CAPTURE, not against now: a
    # transition from last week legitimately had a fresh receipt then. Comparing to now
    # would fault correct history; not comparing at all lets a writer cite a year-old
    # receipt as green evidence.
    gaps.extend(_receipt_freshness_gaps(captured_at, actual_run_at))
    return gaps


def _receipt_freshness_gaps(captured_at: object, run_at: datetime | None) -> list[str]:
    captured = parse_timestamp(captured_at)
    if captured is None or run_at is None:
        return ["slo_snapshot_freshness_unverifiable"]
    age = captured - run_at
    if age < -timedelta(minutes=5):
        return ["slo_snapshot_receipt_ran_after_capture"]
    if age > timedelta(hours=MAX_FRESHNESS_HOURS):
        return ["slo_snapshot_receipt_stale_at_capture"]
    return []


def scheduler_enablement_gaps(scheduler: object) -> tuple[str, list[dict[str, Any]]]:
    """Grade a box-local timer-enablement probe. Returns (reason, offenders).

    Fails closed on every unreadable shape. The three guards that matter, each of
    which a prior review round on this issue caught missing somewhere else:

      * absent probe -> red, never green-by-omission;
      * declared_count == 0 -> red. An empty declared set would otherwise grade
        "no offenders" as healthy, so deleting this box's manifest rows (or a parse
        that silently matched nothing) would read as a fully-scheduled box. This is
        the empty-input-set shape, and it has landed on #1100 seven times already;
      * len(units) != declared_count -> red. A truncated probe cannot support a
        no-offender verdict, because the offender could sit outside the sample.
    """
    if not isinstance(scheduler, dict):
        return "scheduler_probe_absent", []
    if scheduler.get("available") is not True:
        reason = scheduler.get("reason")
        return (reason if isinstance(reason, str) and reason else "scheduler_probe_unavailable"), []
    if scheduler.get("box") not in MANIFEST_BOXES_FOR:
        return "box_unresolved", []
    declared_count = scheduler.get("declared_count")
    if not isinstance(declared_count, int) or isinstance(declared_count, bool) or declared_count <= 0:
        return "no_declared_timers_for_box", []
    units = scheduler.get("units")
    if not isinstance(units, list) or len(units) != declared_count:
        return "enablement_probe_incomplete", []

    offenders: list[dict[str, Any]] = []
    for entry in units:
        if not isinstance(entry, dict) or not isinstance(entry.get("unit"), str) or not entry["unit"].strip():
            offenders.append({"unit": None, "state": "unreadable_probe_row"})
            continue
        state = entry.get("state")
        if not isinstance(state, str) or state.strip() != ENABLED_STATE:
            offenders.append({
                "unit": entry["unit"],
                "state": state.strip() if isinstance(state, str) and state.strip() else "unreadable",
            })
    if offenders:
        return "declared_timer_not_enabled", offenders
    return "ok", []


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_fresh(value: object, now: datetime) -> bool:
    observed = parse_timestamp(value)
    return observed is not None and now - observed <= timedelta(hours=MAX_FRESHNESS_HOURS)


def names_report(expected: list[str], observed: list[str]) -> dict[str, Any]:
    counts = Counter(name for name in observed if isinstance(name, str))
    wanted = sorted(set(expected))
    return {
        "expected_count": len(wanted),
        "observed_count": sum(counts[name] for name in wanted),
        "missing": [name for name in wanted if counts[name] == 0],
        "duplicates": sorted(name for name in wanted if counts[name] > 1),
    }


def evaluate_checks(
    database: dict[str, Any],
    crosstrade_names: list[str],
    now: datetime,
    deploy_verification: dict[str, Any],
    scheduler: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    # Defaulting to None is deliberate and fail-CLOSED: a caller that forgets the
    # scheduler probe gets a red check, not a silent pass.
    plan = database.get("plan") if isinstance(database.get("plan"), dict) else {}
    freshness = database.get("freshness") if isinstance(database.get("freshness"), list) else []
    freshness_by_producer = {
        str(row.get("producer")): row for row in freshness if isinstance(row, dict) and row.get("producer") is not None
    }
    controller_fresh = bool(plan.get("id")) and is_fresh(plan.get("input_as_of"), now)
    producer_fresh = (
        set(freshness_by_producer) == EXPECTED_PRODUCERS
        and all(row.get("is_fresh") is True and is_fresh(row.get("observed_at"), now)
                for row in freshness_by_producer.values())
    )
    freshness_ok = controller_fresh and producer_fresh

    ledger = database.get("ledger") if isinstance(database.get("ledger"), dict) else {}
    planned = ledger.get("planned_count")
    applied = ledger.get("applied_count")
    counts_valid = all(isinstance(value, int) and not isinstance(value, bool) and value >= 0
                       for value in (planned, applied))
    mode = plan.get("mode")
    # Observe plans contain proposals, never an obligation to execute them.
    # A write in observe mode is still an invariant violation, even when its
    # count happens to equal the number of proposed actions.
    expected_applied = 0 if mode == "observe" else planned
    ledger_ok = (bool(plan.get("id")) and counts_valid
                 and mode in {"observe", "bounded_write", "campaign"}
                 and applied == expected_applied)

    accounts = database.get("accounts") if isinstance(database.get("accounts"), dict) else {}
    expected = accounts.get("ralph_names") if isinstance(accounts.get("ralph_names"), list) else []
    nt_names = accounts.get("nt_names") if isinstance(accounts.get("nt_names"), list) else []
    ralph = names_report(sorted(set(expected)), expected)
    crosstrade = names_report(expected, crosstrade_names)
    nt = names_report(expected, nt_names)
    accounts_ok = all(not source["missing"] and not source["duplicates"] for source in (ralph, crosstrade, nt))

    deploy_result = deploy_verification.get("result") if isinstance(deploy_verification, dict) else None
    deploy_not_applicable = (
        deploy_result == "not_applicable"
        and deploy_verification.get("reasons") == ["no_promoted_canary_rollout"]
    )
    deploy_ok = deploy_result == "pass" or deploy_not_applicable

    digest = database.get("digest") if isinstance(database.get("digest"), dict) else {}
    delivered_at = digest.get("delivered_at")
    if not digest or not delivered_at:
        digest_ok = False
        digest_reason = "no_delivery_receipt"
    elif parse_timestamp(delivered_at) is None:
        digest_ok = False
        digest_reason = "unparseable_delivered_at"
    elif not is_fresh(delivered_at, now):
        digest_ok = False
        digest_reason = "delivery_stale"
    # A receipt that proves delivery but not actionability is not proof the classifier ran.
    # Pre-migration NULLs therefore stay red until a real digest writes the evidence.
    elif (not isinstance(digest.get("actionable_signals"), list)
          or not isinstance(digest.get("actionable_new_count"), int)
          or isinstance(digest.get("actionable_new_count"), bool)
          or digest.get("actionable_new_count") < 0
          or not isinstance(digest.get("actionable_carried_count"), int)
          or isinstance(digest.get("actionable_carried_count"), bool)
          or digest.get("actionable_carried_count") < 0):
        digest_ok = False
        digest_reason = "digest_actionability_unrecorded"
    # Liveness is not content. Until 2026-08-03 the digest delivered every day with its
    # campaign block reduced to one "unavailable" line — install-api-internal-secret.sh
    # provisions RALPH_API_INTERNAL_SECRET into the api/dashboard UNITS, while the digest
    # oneshot reads engine/.env — and this check stayed green the whole time because it
    # only proved a message arrived. A digest that cannot read the campaign it exists to
    # report is a degraded campaign digest, so say so.
    elif any(
        isinstance(signal, dict) and signal.get("kind") == "campaign_unavailable"
        for signal in digest.get("actionable_signals") or []
    ):
        digest_ok = False
        digest_reason = "digest_campaign_unavailable"
    else:
        digest_ok = True
        digest_reason = "ok"

    capacity = database.get("capacity") if isinstance(database.get("capacity"), dict) else {}
    ceiling_value = capacity.get("safe_capacity_ceiling")
    safe_capacity_ceiling = ceiling_value if isinstance(ceiling_value, int) and not isinstance(ceiling_value, bool) else None
    active_value = capacity.get("active_bench_accounts")
    active_bench_accounts = active_value if isinstance(active_value, int) and not isinstance(active_value, bool) else None
    occupied = capacity.get("occupied_active_bench_seats")
    demand_valid = isinstance(occupied, int) and not isinstance(occupied, bool) and occupied >= 0
    measured_at = capacity.get("measured_at")
    if safe_capacity_ceiling is None or safe_capacity_ceiling <= 0:
        capacity_reason = "ceiling_unmeasured"
    elif not is_fresh(measured_at, now):
        capacity_reason = "ceiling_evidence_stale"
    elif not demand_valid:
        capacity_reason = "enabled_capacity_unavailable"
    elif occupied > safe_capacity_ceiling:
        capacity_reason = "ceiling_exceeded"
    else:
        capacity_reason = "ok"

    certificates = database.get("certificates")
    granting_event_count = certificates.get("granting_event_count") if isinstance(certificates, dict) else None
    unbacked_event_count = certificates.get("unbacked_event_count") if isinstance(certificates, dict) else None
    unbacked_event_ids = certificates.get("unbacked_event_ids") if isinstance(certificates, dict) else []
    orphan_fingerprint_event_count = (
        certificates.get("orphan_fingerprint_event_count") if isinstance(certificates, dict) else None
    )
    orphan_fingerprint_event_ids = certificates.get("orphan_fingerprint_event_ids") if isinstance(certificates, dict) else []
    certificate_payload_valid = (
        isinstance(certificates, dict)
        and isinstance(granting_event_count, int) and not isinstance(granting_event_count, bool)
        and isinstance(unbacked_event_count, int) and not isinstance(unbacked_event_count, bool)
        and isinstance(unbacked_event_ids, list)
        and isinstance(orphan_fingerprint_event_count, int) and not isinstance(orphan_fingerprint_event_count, bool)
        and isinstance(orphan_fingerprint_event_ids, list)
    )
    if not certificate_payload_valid:
        certificate_reason = "certificate_payload_missing"
    elif unbacked_event_count > 0:
        certificate_reason = "unbacked_certificate_grant"
    elif orphan_fingerprint_event_count > 0:
        certificate_reason = "certificate_fingerprint_absent_from_current_catalog"
    else:
        certificate_reason = "ok"

    activation = database.get("activation") if isinstance(database.get("activation"), dict) else None
    activation_transitions = activation.get("transitions") if isinstance(activation, dict) else None
    if activation is None or not isinstance(activation_transitions, list):
        activation_offenders: list[dict[str, Any]] = []
        activation_reason = "activation_payload_missing"
    else:
        activation_offenders = []
        # A bounded sample that does not cover the post-contract population cannot
        # support a "no violations" verdict — an incomplete transition could sit
        # outside it. Say so instead of grading the sample as if it were the whole.
        post_contract_count = activation.get("post_contract_count")
        sample_covers_population = (
            isinstance(post_contract_count, int)
            and not isinstance(post_contract_count, bool)
            and post_contract_count == len(activation_transitions)
        )
        for transition in activation_transitions:
            if not isinstance(transition, dict):
                activation_offenders.append({"id": None, "missing": ["unreadable_transition_row"]})
                continue
            missing = activation_evidence_gaps(transition)
            if missing:
                activation_offenders.append({"id": transition.get("id"), "mode": transition.get("mode"), "missing": missing})
        if activation_offenders:
            activation_reason = "transition_evidence_incomplete"
        elif not sample_covers_population:
            activation_reason = "transition_sample_truncated"
        else:
            activation_reason = "ok"

    scheduler_reason, scheduler_offenders = scheduler_enablement_gaps(scheduler)
    scheduler_probe = scheduler if isinstance(scheduler, dict) else {}
    scheduler_box = scheduler_probe.get("box") if scheduler_probe.get("box") in MANIFEST_BOXES_FOR else None
    # Name the box this verdict covers AND the box it does not. A box-local probe that
    # reported a bare pass/fail would be a bounded sample presented as the population —
    # the exact shape a prior review round on this issue caught being graded as if it
    # covered everything. ralph-discovery cannot reach ralph-live over ssh (host key
    # verification fails, verified 2026-08-10), so cross-box grading is not available
    # here and must not be implied.
    ungraded_boxes = sorted(box for box in MANIFEST_BOXES_FOR if box != scheduler_box)

    certificate_evidence = {
        "granting_event_count": granting_event_count if isinstance(granting_event_count, int)
        and not isinstance(granting_event_count, bool) else None,
        "unbacked_event_count": unbacked_event_count if isinstance(unbacked_event_count, int)
        and not isinstance(unbacked_event_count, bool) else None,
        "unbacked_event_ids": unbacked_event_ids if isinstance(unbacked_event_ids, list) else [],
        "orphan_fingerprint_event_count": orphan_fingerprint_event_count
        if isinstance(orphan_fingerprint_event_count, int)
        and not isinstance(orphan_fingerprint_event_count, bool) else None,
        "orphan_fingerprint_event_ids": orphan_fingerprint_event_ids
        if isinstance(orphan_fingerprint_event_ids, list) else [],
        "reason": certificate_reason,
    }

    return [
        {"id": "daily_producers_and_controller_fresh", "blocking": True, "ok": freshness_ok,
         "evidence": {"plan_id": plan.get("id"), "controller_input_as_of": plan.get("input_as_of"),
                      "expected_producers": sorted(EXPECTED_PRODUCERS), "producers": freshness}},
        {"id": "allocator_planned_writes_equal_applied_writes", "blocking": True, "ok": ledger_ok,
         "evidence": {"plan_id": plan.get("id"), "mode": mode, "planned_count": planned,
                      "expected_applied_count": expected_applied, "applied_count": applied}},
        {"id": "nt_crosstrade_ralph_account_namespace_reconciled", "blocking": True, "ok": accounts_ok,
         "evidence": {"ralph_expected_count": len(set(expected)), "ralph": ralph, "crosstrade": crosstrade, "nt": nt}},
        {"id": "canary_expected_commit_and_canary_first_verified", "blocking": True, "ok": deploy_ok,
         "evidence": deploy_verification if isinstance(deploy_verification, dict)
         else {"result": "fail", "reasons": ["malformed_deploy_verification"]}},
        {"id": "daily_digest_delivered_within_26h", "blocking": True, "ok": digest_ok,
         "evidence": {"last_trading_date": digest.get("trading_date"), "delivered_at": delivered_at,
                      "part_count": digest.get("part_count"),
                      "actionable_new_count": digest.get("actionable_new_count"),
                      "actionable_carried_count": digest.get("actionable_carried_count"),
                      "campaign_unavailable": digest_reason == "digest_campaign_unavailable",
                      "max_age_hours": MAX_FRESHNESS_HOURS, "reason": digest_reason}},
        {"id": "configured_capacity_within_measured_safe_ceiling", "blocking": True, "ok": capacity_reason == "ok",
         "evidence": {"active_bench_accounts": active_bench_accounts, "safe_capacity_ceiling": safe_capacity_ceiling,
                      "occupied_active_bench_seats": occupied if demand_valid else None, "demand_basis": "enabled_bench_seats",
                      "measured_at": measured_at, "max_age_hours": MAX_FRESHNESS_HOURS, "reason": capacity_reason}},
        {"id": "certificate_grants_backed_by_current_fingerprint_evidence", "blocking": True,
         "ok": certificate_reason == "ok", "evidence": certificate_evidence},
        {"id": "activation_transitions_record_required_evidence", "blocking": True,
         "ok": activation_reason == "ok",
         "evidence": {
             "contract_since": ACTIVATION_EVIDENCE_CONTRACT_SINCE,
             "legacy_max_id": ACTIVATION_EVIDENCE_LEGACY_MAX_ID,
             "required_keys": list(ACTIVATION_EVIDENCE_REQUIRED_KEYS),
             "inspected_count": (activation or {}).get("inspected_count"),
             "post_contract_count": (activation or {}).get("post_contract_count"),
             # Named, never silent: pre-contract transitions are excluded from the verdict,
             # so a legacy backlog can never be mistaken for coverage.
             "legacy_transitions_excluded": (activation or {}).get("legacy_transitions_excluded"),
             "offending_transitions": activation_offenders[:20],
             "offending_count": len(activation_offenders),
             "reason": activation_reason,
         }},
        # "did each daily producer and controller run complete on fresh inputs?" has a
        # precondition every other check assumes: the producer is actually SCHEDULED.
        {"id": "declared_timers_enabled_on_this_box", "blocking": True,
         "ok": scheduler_reason == "ok",
         "evidence": {
             "scope": "box_local",
             "box": scheduler_box,
             "ungraded_boxes": ungraded_boxes,
             "ownership_source": UNITS_MANIFEST_RELPATH,
             "declared_count": scheduler_probe.get("declared_count"),
             "offending_units": scheduler_offenders[:20],
             "offending_count": len(scheduler_offenders),
             "reason": scheduler_reason,
         }},
    ]


def receipt_payload(
    database: dict[str, Any],
    crosstrade_names: list[str],
    checks: list[dict[str, Any]],
    deploy_verification: dict[str, Any],
    scheduler: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "database": database,
        "crosstrade_account_count": len(crosstrade_names),
        # Persisted so the enablement verdict is re-derivable from the receipt alone,
        # rather than trusting the summary line the producer wrote about itself.
        "scheduler": scheduler if isinstance(scheduler, dict) else {"available": False, "reason": "scheduler_probe_absent"},
        "canary_actuator": {
            "issue": 1097,
            "status": "wired",
            "deploy_verification": deploy_verification,
        },
        "check_ids": [check["id"] for check in checks],
    }


def read_declared_timers(manifest_path: str, box: str) -> list[str]:
    """Timers UNITS_MANIFEST.tsv declares this box must have ENABLED.

    Reads the manifest itself — the deploy plane's single ownership source — rather
    than keeping a second list here, which is the "no second source of truth" rule
    this issue's non-goals state outright. `none` and `system:*` rows are excluded:
    the former ships deliberately inert, the latter is installed by hand at system
    scope and is invisible to `systemctl --user` by design.

    Every non-comment row must PARSE. A row that is silently skipped shrinks the
    declared set, and because declared_count is derived from that same set, the
    truncation guard cannot fire — so one un-parseable row for a disabled timer would
    have produced a fully GREEN verdict. That is a dropped protection, not a smaller
    sample, so an unreadable ownership file fails the whole probe closed instead.
    """
    if box not in MANIFEST_BOXES_FOR:
        raise ValueError(f"unknown box {box!r}; expected one of {sorted(MANIFEST_BOXES_FOR)}")
    declared: set[str] = set()
    for number, raw in enumerate(open(manifest_path, encoding="utf-8"), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = raw.rstrip("\n").split("\t")
        if len(fields) < 2 or not fields[0].strip() or not fields[1].strip():
            raise ManifestRowError(f"line {number}: expected <unit>\\t<box>\\t<reason>, got {line!r}")
        unit, unit_box = fields[0].strip(), fields[1].strip()
        if unit_box not in MANIFEST_BOX_VOCABULARY:
            raise ManifestRowError(f"line {number}: unknown box {unit_box!r} for unit {unit!r}")
        if not unit.endswith(".timer"):
            continue
        if unit_box in MANIFEST_BOXES_FOR[box]:
            declared.add(unit)
    return sorted(declared)


def resolve_box() -> str | None:
    """Resolve box identity through the ONE production resolver (#1421 ladder).

    Shells out to scripts/smoke-audit-timers.sh --resolve-box instead of copying its
    asymmetric web-before-engine topology test. Reimplementing a resolver that
    disagrees with production in a way no offline test can see is gotcha #115.
    """
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "smoke-audit-timers.sh")
    try:
        completed = subprocess.run(["bash", script, "--resolve-box"],
                                   capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    box = completed.stdout.strip()
    return box if box in MANIFEST_BOXES_FOR else None


def units_manifest_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), UNITS_MANIFEST_RELPATH)


def probe_scheduler_enablement(manifest_path: str | None = None) -> dict[str, Any]:
    """Box-local: declared timer ownership vs each timer's real systemd state."""
    unavailable = {"scope": "box_local", "box": None, "declared_count": 0, "units": [], "available": False}
    box = resolve_box()
    if box is None:
        return {**unavailable, "reason": "box_unresolved"}
    manifest_path = manifest_path or units_manifest_path()
    try:
        declared = read_declared_timers(manifest_path, box)
    except OSError as error:
        return {**unavailable, "box": box, "reason": "units_manifest_unreadable", "error": str(error)}
    except ManifestRowError as error:
        return {**unavailable, "box": box, "reason": "units_manifest_unparseable", "error": str(error)}
    if not declared:
        return {**unavailable, "box": box, "reason": "no_declared_timers_for_box"}

    units: list[dict[str, Any]] = []
    for unit in declared:
        if not UNIT_NAME_PATTERN.match(unit):
            units.append({"unit": unit, "state": "unsafe_unit_name"})
            continue
        try:
            completed = subprocess.run(["systemctl", "--user", "is-enabled", unit],
                                       capture_output=True, text=True, check=False, timeout=60)
        except (OSError, subprocess.SubprocessError):
            # No systemd at all (a container, a broken user manager) cannot be graded
            # per-unit — abandon the whole probe rather than report partial offenders.
            return {**unavailable, "box": box, "reason": "systemctl_unavailable"}
        lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
        units.append({"unit": unit, "state": lines[-1] if lines else "unreadable"})
    return {"scope": "box_local", "box": box, "ownership_source": UNITS_MANIFEST_RELPATH,
            "declared_count": len(declared), "units": units, "available": True, "reason": "ok"}


def run_canary_deploy_verification() -> dict[str, Any]:
    """Lazy import keeps the pure reverse-check helpers fixture-friendly."""
    from canary_deploy_verify import verify_latest_deploy

    return verify_latest_deploy(
        host=os.environ.get("RALPH_LIVE_HOST", "ralph-live"),
        repo_dir=os.environ.get("RALPH_LIVE_REPO_DIR", "~/live/ralph-trades-v3"),
    )


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def database_connection(kind: str) -> tuple[dict[str, str], list[str]]:
    """Return an explicit read or append-writer connection, never a shared fallback.

    The process may read as the ordinary runtime role, but receipt insertion must
    use the separately provisioned independent producer credential. Missing writer
    material is an operational failure, not a fallback to `ralph`.
    """
    prefix = f"CAMPAIGN_REVERSE_CHECK_{kind}_"
    required = ("HOST", "PORT", "DB", "USER", "PASSWORD")
    values = {key: os.environ.get(prefix + key, "").strip() for key in required}
    missing = [prefix + key for key, value in values.items() if not value]
    if missing:
        raise RuntimeError(f"campaign reverse-check {kind.lower()} database configuration missing: {', '.join(missing)}")
    if kind == "WRITER" and values["USER"] in {"ralph", os.environ.get("CAMPAIGN_REVERSE_CHECK_READER_USER", "").strip()}:
        raise RuntimeError("campaign reverse-check writer identity must be distinct from the runtime/read role")
    env = os.environ.copy()
    env["PGPASSWORD"] = values["PASSWORD"]
    command = [env.get("RALPH_PSQL_BIN", "psql"), "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
               "-h", values["HOST"], "-p", values["PORT"], "-U", values["USER"], "-d", values["DB"]]
    return env, command


def read_database_payload() -> dict[str, Any]:
    query = r"""
WITH latest_plan AS (
  SELECT id,mode,input_as_of,generated_at FROM evidence_velocity_daily_plans ORDER BY generated_at DESC,id DESC LIMIT 1
), mutation_actions AS (
  SELECT a.* FROM evidence_velocity_actions a JOIN latest_plan p ON p.id=a.plan_id
  WHERE a.disposition IN ('release_certified','replace_candidate')
), active_ralph AS (
  SELECT COALESCE(broker_account_name,name) AS name FROM sim_accounts
  WHERE role='bench' AND is_active AND COALESCE(broker_account_name,name) ~ '^SimRalph-[0-9]+$'
), nt_current AS (
  SELECT DISTINCT ON (account_name) account_name FROM nt_account_snapshots
  WHERE account_name ~ '^SimRalph-[0-9]+$' ORDER BY account_name,received_at DESC,id DESC
), capacity_counts AS (
  SELECT count(*) FILTER (WHERE role='bench' AND is_active)::int AS active_bench_accounts,
    count(*) FILTER (WHERE role='bench' AND is_active AND EXISTS (
      SELECT 1 FROM live_strategies ls WHERE ls.sim_account_id=sa.id AND ls.role='bench' AND ls.is_enabled
    ))::int AS occupied_active_bench_seats FROM sim_accounts sa
), proven_ceiling AS (
  SELECT safe_capacity_ceiling, measured_at FROM campaign_safe_capacity_measurements
  WHERE verdict='proven' AND safe_capacity_ceiling IS NOT NULL
  ORDER BY measured_at DESC, id DESC LIMIT 1
), activation_recent AS (
  -- Only transitions recorded at or after the evidence contract took effect are graded.
  -- The excluded legacy count is reported alongside, so the carve-out is auditable.
  SELECT id, mode, previous_enabled, new_enabled, evidence FROM campaign_activation_transitions
  WHERE id > 10 OR transitioned_at >= timestamptz '2026-08-10T00:00:00Z'
  ORDER BY id DESC LIMIT 500
), granting_certificate_events AS (
  -- pooled_matched/pooled_regimes/distinct_seats/verified_seats are NULLABLE, so the
  -- predicate can evaluate to NULL. Without the COALESCE, `WHERE NOT evidence_qualified`
  -- drops those rows and an event with missing evidence reads as backed — fail-OPEN, the
  -- exact class this reverse check exists to catch. NULL evidence is unqualified evidence.
  SELECT e.id,
    COALESCE(e.status = 'archetype_verified'
      AND e.source_verifier_run_id IS NOT NULL AND e.source_run_at IS NOT NULL
      AND e.source_config_version IS NOT NULL AND e.source_threshold_version IS NOT NULL
      AND e.pooled_matched >= 20 AND e.pooled_regimes >= 2
      AND e.distinct_seats >= 3 AND e.verified_seats >= 3
      AND jsonb_array_length(COALESCE(e.contributing_seat_ids, '[]'::jsonb)) > 0
      AND jsonb_array_length(COALESCE(e.contributing_winner_ids, '[]'::jsonb)) > 0, FALSE) AS evidence_qualified,
    EXISTS (
      SELECT 1 FROM archetype_catalog_targets t
      JOIN archetype_catalog_snapshots s ON s.id = t.snapshot_id AND s.is_current
      WHERE t.archetype_key = e.archetype_key
        AND t.key_schema_version = e.key_schema_version
        AND t.execution_fingerprint = e.execution_fingerprint
        AND t.fingerprint_schema_version = e.fingerprint_schema_version
    ) AS fingerprint_in_current_catalog,
    EXISTS (
      SELECT 1 FROM archetype_certificate_events sup
      WHERE sup.archetype_key = e.archetype_key
        AND sup.key_schema_version = e.key_schema_version
        AND sup.supersedes_fingerprint = e.execution_fingerprint
    ) AS superseded
  FROM archetype_certificate_events e
  WHERE e.event_type IN ('certified', 'recertified') AND e.resulting_lifecycle = 'certified'
)
SELECT jsonb_build_object(
  'plan', COALESCE((SELECT jsonb_build_object('id',id,'mode',mode,'input_as_of',input_as_of,'generated_at',generated_at) FROM latest_plan), '{}'::jsonb),
  'freshness', COALESCE((SELECT jsonb_agg(jsonb_build_object('producer',f.producer,'observed_at',f.observed_at,'is_fresh',f.is_fresh,'blockers',f.blockers) ORDER BY f.producer)
    FROM evidence_velocity_producer_freshness f JOIN latest_plan p ON p.id=f.plan_id), '[]'::jsonb),
  'ledger', jsonb_build_object('planned_count',COALESCE((SELECT count(*) FROM mutation_actions),0),
    'applied_count',COALESCE((SELECT count(*) FROM mutation_actions WHERE applied_at IS NOT NULL),0)),
  'accounts', jsonb_build_object('ralph_names',COALESCE((SELECT jsonb_agg(name ORDER BY name) FROM active_ralph),'[]'::jsonb),
    'nt_names',COALESCE((SELECT jsonb_agg(account_name ORDER BY account_name) FROM nt_current),'[]'::jsonb)),
  'capacity', jsonb_build_object(
    'active_bench_accounts',(SELECT active_bench_accounts FROM capacity_counts),
    'occupied_active_bench_seats',(SELECT occupied_active_bench_seats FROM capacity_counts),
    'safe_capacity_ceiling',(SELECT safe_capacity_ceiling FROM proven_ceiling),
    'measured_at',(SELECT measured_at FROM proven_ceiling)),
  'digest', COALESCE((SELECT jsonb_build_object(
    'trading_date',trading_date,'delivered_at',delivered_at,'part_count',part_count,
    'actionable_signals',actionable_signals,'actionable_new_count',actionable_new_count,
    'actionable_carried_count',actionable_carried_count)
    FROM daily_digest_deliveries ORDER BY trading_date DESC LIMIT 1), '{}'::jsonb),
  'activation', jsonb_build_object(
    'contract_since', '2026-08-10T00:00:00Z',
    'inspected_count', (SELECT count(*)::int FROM activation_recent),
    -- The sample is bounded; the population count is not. A sample smaller than the
    -- population means violations could sit outside it, which fails closed below
    -- rather than reading as "no violations found".
    'post_contract_count', (SELECT count(*)::int FROM campaign_activation_transitions
      WHERE id > 10 OR transitioned_at >= timestamptz '2026-08-10T00:00:00Z'),
    'legacy_transitions_excluded', (SELECT count(*)::int FROM campaign_activation_transitions
      WHERE id <= 10 AND transitioned_at < timestamptz '2026-08-10T00:00:00Z'),
    'transitions', COALESCE((SELECT jsonb_agg(jsonb_build_object(
      'id', a.id, 'mode', a.mode,
      'previous_enabled', a.previous_enabled, 'new_enabled', a.new_enabled,
      -- Direction is load-bearing: an ARM on unavailable SLO evidence is only legitimate
      -- with a recorded acknowledgement, and a DISARM is legitimate regardless.
      'states_before_mode_enabled', CASE WHEN jsonb_typeof(a.evidence->'states_before')='array' THEN
        (SELECT s->'enabled' FROM jsonb_array_elements(a.evidence->'states_before') s
          WHERE s->>'mode' = a.mode LIMIT 1) END,
      'evidence_keys', COALESCE((SELECT jsonb_agg(k ORDER BY k) FROM jsonb_object_keys(a.evidence) AS k), '[]'::jsonb),
      -- Key NAMES prove nothing: a bypass writer can spell all four and store junk.
      -- These are the VALUES the contract actually constrains.
      'captured_at', a.evidence->>'captured_at',
      'captured_at_type', jsonb_typeof(a.evidence->'captured_at'),
      'campaign_health_type', jsonb_typeof(a.evidence->'campaign_health'),
      'states_before_type', jsonb_typeof(a.evidence->'states_before'),
      'states_before_length', CASE WHEN jsonb_typeof(a.evidence->'states_before')='array'
        THEN jsonb_array_length(a.evidence->'states_before') END,
      'states_before_modes', CASE WHEN jsonb_typeof(a.evidence->'states_before')='array' THEN
        COALESCE((SELECT jsonb_agg(s->>'mode') FROM jsonb_array_elements(a.evidence->'states_before') s
          WHERE jsonb_typeof(s)='object' AND jsonb_typeof(s->'mode')='string'
            AND jsonb_typeof(s->'enabled')='boolean'), '[]'::jsonb) END,
      'slo_snapshot', a.evidence->'slo_snapshot',
      -- Provenance FIELDS are self-asserted. This joins the claimed receipt back to the
      -- producer's own table so a forged id/run_at/status/failing_checks cannot stand.
      'slo_receipt', CASE WHEN (a.evidence->'slo_snapshot'->>'receipt_id') ~ '^[0-9]+$' THEN
        (SELECT jsonb_build_object('id', r.id, 'run_at', r.run_at, 'status', r.status,
           'failing_checks', COALESCE((SELECT jsonb_agg(c->>'id' ORDER BY c->>'id')
             FROM jsonb_array_elements(r.checks) c
             WHERE c->'blocking' = 'true'::jsonb AND c->'ok' IS DISTINCT FROM 'true'::jsonb), '[]'::jsonb))
         FROM evidence_velocity_campaign_reverse_check_results r
         WHERE r.id = (a.evidence->'slo_snapshot'->>'receipt_id')::bigint) END
    ) ORDER BY a.id DESC) FROM activation_recent a), '[]'::jsonb)),
  'certificates', jsonb_build_object(
    'granting_event_count', (SELECT count(*)::int FROM granting_certificate_events),
    'unbacked_event_count', (SELECT count(*)::int FROM granting_certificate_events WHERE NOT evidence_qualified),
    'unbacked_event_ids', COALESCE((SELECT jsonb_agg(id ORDER BY id) FROM (
      SELECT id FROM granting_certificate_events WHERE NOT evidence_qualified ORDER BY id LIMIT 20
    ) capped), '[]'::jsonb),
    'orphan_fingerprint_event_count', (SELECT count(*)::int FROM granting_certificate_events
      WHERE NOT superseded AND NOT fingerprint_in_current_catalog),
    'orphan_fingerprint_event_ids', COALESCE((SELECT jsonb_agg(id ORDER BY id) FROM (
      SELECT id FROM granting_certificate_events
      WHERE NOT superseded AND NOT fingerprint_in_current_catalog ORDER BY id LIMIT 20
    ) capped), '[]'::jsonb)
  )
)::text;
"""
    env, command = database_connection("READER")
    command.extend(["-c", query])
    completed = subprocess.run(command, env=env, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"database reverse-check query failed: {completed.stderr.strip()}")
    try:
        return json.loads(completed.stdout.strip())
    except json.JSONDecodeError as error:
        raise RuntimeError("database reverse-check query returned invalid JSON") from error


def fetch_crosstrade_names() -> list[str]:
    key = os.environ.get("CROSSTRADE_SECRET_KEY")
    if not key:
        raise RuntimeError("CROSSTRADE_SECRET_KEY is required for independent account reconciliation")
    url = os.environ.get("CROSSTRADE_ACCOUNTS_URL", "https://app.crosstrade.io/v1/api/accounts")
    request = Request(url, headers={"Authorization": f"Bearer {key}"})
    try:
        with urlopen(request, timeout=30) as response:
            status = response.getcode()
            body = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise RuntimeError(f"CrossTrade /accounts HTTP {error.code}") from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise RuntimeError(f"CrossTrade /accounts failed: {error}") from error
    if status != 200:
        raise RuntimeError(f"CrossTrade /accounts HTTP {status}")
    accounts = body if isinstance(body, list) else body.get("accounts", []) if isinstance(body, dict) else []
    if not isinstance(accounts, list):
        raise RuntimeError("CrossTrade /accounts returned an invalid account list")
    return [row.get("name") for row in accounts if isinstance(row, dict) and isinstance(row.get("name"), str)]


def pending_drill_canary_requests() -> list[str]:
    """Read pending drill requests through the read-only connection.

    Starting this independent service while a request is open is the explicit
    handshake: the drill only waits; this producer alone runs checks and signs
    the receipt with its append-only writer credential.
    """
    env, command = database_connection("READER")
    query = """SELECT session_token FROM campaign_activation_drill_canary_requests
      WHERE expires_at > clock_timestamp() ORDER BY requested_at ASC"""
    completed = subprocess.run([*command, "-c", query], env=env, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"reverse-check drill request read failed: {completed.stderr.strip()}")
    tokens = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if len(tokens) != len(set(tokens)):
        raise RuntimeError("reverse-check drill request read returned duplicate session tokens")
    return tokens


def append_receipt(
    status: str, plan_id: object, checks: list[dict[str, Any]], payload: dict[str, Any], drill_session_token: str | None = None,
) -> str:
    # One receipt per scheduler day makes a stalled controller observable on
    # every subsequent run while keeping same-day retries idempotent.
    run_day = utc_now().date().isoformat()
    receipt_payload = {**payload, **({"activation_drill_session_token": drill_session_token} if drill_session_token else {})}
    receipt = {"run_day": run_day, "status": status, "plan_id": plan_id, "checks": checks,
               "payload": receipt_payload, "producer_version": PRODUCER_VERSION}
    receipt_hash = "sha256:" + hashlib.sha256(canonical_json(receipt).encode()).hexdigest()
    env, command = database_connection("WRITER")
    # Omitting conflict inference avoids SELECT privilege on receipt_hash. The
    # producer owns neither IDs nor sequence state; retries conflict on the hash.
    query = """INSERT INTO evidence_velocity_campaign_reverse_check_results
      (receipt_hash,status,plan_id,checks,payload,producer_version)
      VALUES (:'receipt_hash',:'status',NULLIF(:'plan_id','')::bigint,:'checks'::jsonb,:'payload'::jsonb,:'producer_version')
      ON CONFLICT DO NOTHING;"""
    command[2:2] = ["-q"]
    command.extend([
        "-v", f"receipt_hash={receipt_hash}", "-v", f"status={status}", "-v", f"plan_id={plan_id or ''}",
        "-v", f"checks={canonical_json(checks)}", "-v", f"payload={canonical_json(receipt_payload)}",
        "-v", f"producer_version={PRODUCER_VERSION}",
    ])
    # psql does NOT apply :'var' interpolation to -c command strings; feed the
    # statement on stdin (script context) so the -v variables are substituted.
    completed = subprocess.run(command, env=env, input=query, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"reverse-check receipt insert failed: {completed.stderr.strip()}")
    # Naming the conflict column requires SELECT privilege, which the independent
    # writer deliberately lacks. Untargeted conflict handling preserves that ACL;
    # verify through the separate reader so a different unique-key conflict (for
    # example, a drifted id sequence) cannot masquerade as an idempotent retry.
    read_env, read_command = database_connection("READER")
    read_command.extend(["-v", f"receipt_hash={receipt_hash}"])
    verified = subprocess.run(read_command, env=read_env, text=True, capture_output=True, check=False,
                              input="SELECT receipt_hash FROM evidence_velocity_campaign_reverse_check_results WHERE receipt_hash=:'receipt_hash';")
    if verified.returncode != 0:
        raise RuntimeError(f"reverse-check receipt verification failed: {verified.stderr.strip()}")
    if verified.stdout.strip() != receipt_hash:
        raise RuntimeError("reverse-check receipt verification failed: expected receipt was not persisted")
    return receipt_hash


def request_poll_alert_state_files() -> tuple[Path, ...]:
    """Return independent persistent state paths for the unattended poller only.

    The systemd unit supplies separate StateDirectory and CacheDirectory paths.
    Cache is a durable fallback if the primary state directory is unreadable or
    unwritable, preserving bounded alerts across fresh oneshot processes.
    """
    primary_configured = os.environ.get(REQUEST_POLL_ALERT_STATE_FILE_ENV, "").strip()
    primary = (
        Path(primary_configured)
        if primary_configured
        else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
        / "ralph" / "campaign-reverse-check-request-poll-alert.json"
    )
    fallback_configured = os.environ.get(REQUEST_POLL_ALERT_FALLBACK_STATE_FILE_ENV, "").strip()
    fallback = (
        Path(fallback_configured)
        if fallback_configured
        else Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "ralph" / "campaign-reverse-check-request-poll-alert.json"
    )
    return (primary,) if fallback == primary else (primary, fallback)


def _read_request_poll_alert_state(path: Path) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError as error:
        print(f"campaign_reverse_checks: request-poll alert state unreadable at {path}: {error}", file=sys.stderr)
        raise
    except json.JSONDecodeError as error:
        print(f"campaign_reverse_checks: request-poll alert state malformed at {path}: {error}", file=sys.stderr)
        return {}
    return state if isinstance(state, dict) else {}


def _write_request_poll_alert_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(canonical_json(state), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def request_poll_failure_key(error: Exception) -> str:
    """Group volatile reader errors into one independently actionable incident."""
    message = str(error)
    if message.startswith("campaign reverse-check reader database configuration missing:"):
        return "reader_credentials_missing"
    if message.startswith("reverse-check drill request read failed:"):
        return "drill_request_reader_failure"
    if message.startswith("database reverse-check query failed:"):
        return "reverse_check_reader_failure"
    return type(error).__name__


def request_poll_failure_state_decision(
    state: dict[str, Any], failure_key: str, now: datetime,
) -> tuple[bool, dict[str, Any]]:
    """Return whether this incident needs a page and its durable next state."""
    previous_key = state.get("failure_key")
    previous_at = parse_timestamp(state.get("notified_at"))
    previous_backoff = state.get("backoff_seconds")
    backoff_seconds = (
        previous_backoff
        if isinstance(previous_backoff, int) and not isinstance(previous_backoff, bool)
        and REQUEST_POLL_ALERT_INITIAL_BACKOFF_SECONDS <= previous_backoff <= REQUEST_POLL_ALERT_MAX_BACKOFF_SECONDS
        else REQUEST_POLL_ALERT_INITIAL_BACKOFF_SECONDS
    )
    if previous_key == failure_key and previous_at is not None:
        if now - previous_at < timedelta(seconds=backoff_seconds):
            return False, state
        backoff_seconds = min(backoff_seconds * 2, REQUEST_POLL_ALERT_MAX_BACKOFF_SECONDS)
    return True, {
        "version": 1,
        "failure_key": failure_key,
        "notified_at": now.isoformat(),
        "backoff_seconds": backoff_seconds,
    }


def claim_request_poll_failure_notification(error: Exception, now: datetime | None = None) -> bool:
    """Claim one bounded alert, reconciling primary and durable fallback state.

    The first CRITICAL alert is attempted even if every state path is unavailable.
    A fallback claim remains authoritative while the primary StateDirectory
    recovers empty, preventing a recovery-edge duplicate page.
    """
    now = now or utc_now()
    failure_key = hashlib.sha256(request_poll_failure_key(error).encode()).hexdigest()
    state_paths = request_poll_alert_state_files()
    primary_path, fallback_paths = state_paths[0], state_paths[1:]
    primary_state: dict[str, Any] | None = None
    primary_next_state: dict[str, Any] | None = None
    primary_recovered_empty = False
    fallback_authoritative_next_state: tuple[Path, dict[str, Any]] | None = None
    try:
        primary_state = _read_request_poll_alert_state(primary_path)
        primary_recovered_empty = not primary_state
        primary_should_notify, primary_next_state = request_poll_failure_state_decision(
            primary_state, failure_key, now,
        )
        if not primary_should_notify:
            return False
    except OSError as state_error:
        print(
            f"campaign_reverse_checks: request-poll alert state unavailable at {primary_path}; trying fallback: {state_error}",
            file=sys.stderr,
        )

    fallback_next_states: list[tuple[Path, dict[str, Any]]] = []
    for fallback_path in fallback_paths:
        try:
            fallback_state = _read_request_poll_alert_state(fallback_path)
            fallback_should_notify, fallback_next_state = request_poll_failure_state_decision(
                fallback_state, failure_key, now,
            )
            fallback_matches_current_incident = (
                fallback_state.get("failure_key") == failure_key
                and parse_timestamp(fallback_state.get("notified_at")) is not None
            )
            if not fallback_should_notify:
                # The fallback may have recorded a claim while StateDirectory was
                # down. Hydrate a recovered primary when possible, but the
                # fallback's active claim is sufficient to suppress this page.
                if primary_state is not None:
                    try:
                        _write_request_poll_alert_state(primary_path, fallback_state)
                    except OSError as state_error:
                        print(
                            f"campaign_reverse_checks: could not reconcile request-poll alert state to {primary_path}: {state_error}",
                            file=sys.stderr,
                        )
                return False
            if primary_recovered_empty and fallback_matches_current_incident:
                # The fallback's window expired, so this invocation must page;
                # still advance from its stored backoff rather than reset a capped
                # incident to the empty primary's five-minute default.
                fallback_authoritative_next_state = (fallback_path, fallback_next_state)
            else:
                fallback_next_states.append((fallback_path, fallback_next_state))
        except OSError as state_error:
            print(
                f"campaign_reverse_checks: request-poll alert state unavailable at {fallback_path}: {state_error}",
                file=sys.stderr,
            )

    if fallback_authoritative_next_state is not None:
        fallback_path, fallback_next_state = fallback_authoritative_next_state
        try:
            _write_request_poll_alert_state(fallback_path, fallback_next_state)
        except OSError as state_error:
            print(
                f"campaign_reverse_checks: request-poll alert state unavailable at {fallback_path}: {state_error}",
                file=sys.stderr,
            )
        else:
            # Fallback is durable evidence of the earlier incident. Hydration is
            # best-effort because the fallback update alone preserves its cadence.
            try:
                _write_request_poll_alert_state(primary_path, fallback_next_state)
            except OSError as state_error:
                print(
                    f"campaign_reverse_checks: could not reconcile request-poll alert state to {primary_path}: {state_error}",
                    file=sys.stderr,
                )
            return True
        # If fallback write failed but the recovered primary is writable, retain
        # the fallback-derived progression there instead of resetting to 300s.
        primary_next_state = fallback_next_state

    if primary_state is not None and primary_next_state is not None:
        try:
            _write_request_poll_alert_state(primary_path, primary_next_state)
            return True
        except OSError as state_error:
            print(
                f"campaign_reverse_checks: request-poll alert state unavailable at {primary_path}; trying fallback: {state_error}",
                file=sys.stderr,
            )
    for fallback_path, fallback_next_state in fallback_next_states:
        try:
            _write_request_poll_alert_state(fallback_path, fallback_next_state)
            return True
        except OSError as state_error:
            print(
                f"campaign_reverse_checks: request-poll alert state unavailable at {fallback_path}: {state_error}",
                file=sys.stderr,
            )
    print(
        "campaign_reverse_checks: every request-poll alert state path is unavailable; notification will be attempted",
        file=sys.stderr,
    )
    return True


def clear_request_poll_failure_notification_backoff() -> None:
    """Make a recovered poll failure immediately page again if it recurs."""
    for state_path in request_poll_alert_state_files():
        try:
            state_path.unlink(missing_ok=True)
        except OSError as error:
            print(f"campaign_reverse_checks: could not clear request-poll alert state at {state_path}: {error}", file=sys.stderr)


def telegram_failure(message: str) -> bool:
    token, chat_id = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("campaign_reverse_checks: Telegram credentials missing; failure alert was not delivered", file=sys.stderr)
        return False
    alert_type = (
        "campaign_reverse_check_degraded"
        if "DEGRADED" in message
        else "campaign_reverse_check_failure"
    )
    severity = "WARNING" if "DEGRADED" in message else "CRITICAL"
    try:
        delivered = notify(
            alert_type,
            "-",
            severity,
            message,
            source="scripts/campaign_reverse_checks.py",
            parse_mode="HTML",
            timeout=30,
        )
    except (URLError, TimeoutError) as error:
        print(f"campaign_reverse_checks: Telegram transport failure: {error}", file=sys.stderr)
        return False
    if not delivered:
        print("campaign_reverse_checks: Telegram delivery failed; failure alert was not delivered", file=sys.stderr)
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent campaign reverse-check producer")
    parser.add_argument("--consume-drill-requests", action="store_true",
                        help="run checks only when an active server-issued drill request is pending")
    args = parser.parse_args(argv)
    try:
        # The daily producer predates the drill-request schema and must remain
        # runnable before that migration. Only the explicit poller consumes its
        # queue, where an absent table is deliberately a loud, non-zero failure.
        drill_requests: list[str] = []
        if args.consume_drill_requests:
            drill_requests = pending_drill_canary_requests()
            if not drill_requests:
                clear_request_poll_failure_notification_backoff()
                print(canonical_json({"status": "idle", "drill_requests_acknowledged": []}))
                return 0
        database = read_database_payload()
        crosstrade_names = fetch_crosstrade_names()
        deploy_verification = run_canary_deploy_verification()
        scheduler = probe_scheduler_enablement()
        checks = evaluate_checks(database, crosstrade_names, utc_now(), deploy_verification, scheduler)
        status = "healthy" if all(check["ok"] for check in checks) else "degraded"
        payload = receipt_payload(database, crosstrade_names, checks, deploy_verification, scheduler)
        # Recheck immediately before append. Final acceptance also joins the
        # request and receipt timestamps in the database, so expiry cannot be
        # raced into a valid drill by a slow producer run.
        if args.consume_drill_requests:
            active_requests = set(pending_drill_canary_requests())
            drill_requests = [token for token in drill_requests if token in active_requests]
            if not drill_requests:
                clear_request_poll_failure_notification_backoff()
                print(canonical_json({"status": "expired", "drill_requests_acknowledged": []}))
                return 0
        receipt_hashes = [append_receipt(status, database.get("plan", {}).get("id"), checks, payload, token)
                          for token in (drill_requests or [None])]
        if args.consume_drill_requests:
            clear_request_poll_failure_notification_backoff()
        print(canonical_json({"status": status, "receipt_hashes": receipt_hashes,
                              "drill_requests_acknowledged": drill_requests, "checks": checks}))
        if status == "degraded":
            failed = ", ".join(check["id"] for check in checks if not check["ok"])
            telegram_failure(f"🚨 <b>Campaign reverse check DEGRADED</b>\nFailed: <code>{failed}</code>\nReceipts: <code>{', '.join(receipt_hashes)}</code>")
            return 2
        return 0
    except Exception as error:
        print(f"campaign_reverse_checks: FAILED: {error}", file=sys.stderr)
        message = f"🚨 <b>Campaign reverse check FAILED</b>\n<code>{error}</code>"
        if not args.consume_drill_requests or claim_request_poll_failure_notification(error):
            telegram_failure(message)
        else:
            print("campaign_reverse_checks: request-poll failure alert suppressed by bounded backoff", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
