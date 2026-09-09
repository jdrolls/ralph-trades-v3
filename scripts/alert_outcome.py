#!/usr/bin/env python3
"""Alert outcome classification for R1/R2 triage (issue #1781).

R1 (repeat_alert_killer) and R2 (critical_alert_promoter) select on severity
alone, so ``reconcile_mismatch`` fires that the engine deliberately dropped --
forward-test suppression, benign close lag explained by a recent broker fill
-- and lifecycle start/success/resolution notifications get promoted into
GitHub issues as if they were unresolved failures. This module supplies the
classification those routines filter on: a per-``alert_fires`` row verdict
that says "may this count as an unresolved failure?"

Append-only contract: ``alert_fires`` is append-only
(migrate_v5-3_alert_fires.sql) -- application code never UPDATEs or DELETEs
rows. Classification is therefore either written at INSERT time (new rows
carry an explicit ``outcome``) or derived at READ time for legacy rows (this
module's SQL joins ``nt_rejection_events``). Nothing here rewrites rows.

Fail-closed default: ``'unclassified'`` is a DERIVED verdict only -- it is
never stored, and it is treated as actionable. A dropped reconcile fire with
no matching benign/expected rejection event is a genuinely silent failure
until proven otherwise, so it pages; blanket-ignoring it would be the exact
silence this issue exists to prevent. If the migration behind the ``outcome``
column is missing, R1/R2 fail closed too: the query errors and the wrapper
pages.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

# ── Storable literals (open vocabulary per migrate_v5-4_alert_fires_outcome.sql; the CHECK was deliberately omitted so future literals stay additive at deploy) ───────────────

OUTCOME_ACTIONABLE = "actionable"
OUTCOME_LIFECYCLE_START = "lifecycle_start"
OUTCOME_LIFECYCLE_PROGRESS = "lifecycle_progress"
OUTCOME_LIFECYCLE_SUCCESS = "lifecycle_success"
OUTCOME_LIFECYCLE_RESOLVED = "lifecycle_resolved"
OUTCOME_EXPECTED_SUPPRESSED = "expected_suppressed"
OUTCOME_BENIGN_CLOSE_LAG = "benign_close_lag"

# Derived-only verdict: never stored, treated as actionable (fail-closed).
OUTCOME_UNCLASSIFIED = "unclassified"

# The seven literals the CHECK constraint allows to be stored.
OUTCOME_CHOICES = (
    OUTCOME_ACTIONABLE,
    OUTCOME_LIFECYCLE_START,
    OUTCOME_LIFECYCLE_PROGRESS,
    OUTCOME_LIFECYCLE_SUCCESS,
    OUTCOME_LIFECYCLE_RESOLVED,
    OUTCOME_EXPECTED_SUPPRESSED,
    OUTCOME_BENIGN_CLOSE_LAG,
)

# Verdicts that MAY count as an unresolved failure for triage.
ACTIONABLE_OUTCOMES = (OUTCOME_ACTIONABLE, OUTCOME_UNCLASSIFIED)

# Verdicts that must NEVER be promoted as unresolved failures.
NON_ACTIONABLE_OUTCOMES = (
    OUTCOME_LIFECYCLE_START,
    OUTCOME_LIFECYCLE_PROGRESS,
    OUTCOME_LIFECYCLE_SUCCESS,
    OUTCOME_LIFECYCLE_RESOLVED,
    OUTCOME_EXPECTED_SUPPRESSED,
    OUTCOME_BENIGN_CLOSE_LAG,
)

# Legacy-row derivation constants. detected_at is a naive TIMESTAMP written
# with NOW() under the session TimeZone; fired_at::timestamp converts through
# the same GUC, so writer and reader share one wall-clock base regardless of
# the server timezone. The window absorbs writer/commit skew (the audit INSERT
# is scheduled a beat after the rejection event), not timezone offsets.
_MATCH_WINDOW = timedelta(minutes=90)

# The engine writes reason=f"db_pos={db_pos} nt_pos={nt_pos}". This matches a
# NONZERO db_pos with nt_pos=0 -- i.e. close lag the broker has since filled
# (benign), checked before the generic forward-test branch so legacy rows get
# the same precedence the issue specifies for new rows.
_BENIGN_CLOSE_LAG_REASON = re.compile(r"db_pos=-?[1-9][0-9]* nt_pos=0$")

# reconcile_mismatch subjects are "{strategy_id}:{instrument}"; the guard
# prevents a ::int cast error on any unexpected subject format.
_SUBJECT_GUARD = re.compile(r"^[0-9]+:")

_MATCH_ACTIONS = ("alert_skipped_forward_test", "alert_suppressed_db_lag")


def outcome_sql(alias: str = "af") -> str:
    """SQL classification expression for one alert_fires row (no semicolon).

    CASE order is the contract: a stored non-NULL outcome short-circuits
    derivation. Legacy NULL rows derive from the nearest nt_rejection_events
    row within +/-90 minutes of fired_at. Both sides of that comparison cast
    through the session TimeZone (``fired_at::timestamp`` converts the instant
    using the same GUC that ``NOW()`` used for the naive ``detected_at``), so
    the window survives any server timezone; it absorbs writer/commit skew,
    not UTC-vs-local offsets (the two writes share one session, so there is
    no offset to absorb). The reason regex classifies benign close lag
    BEFORE the generic forward-test suppression branch, retroactively
    honoring the issue's precedence for rows written before the outcome
    column existed.

    Unmatched rows MUST fall to 'unclassified' -> actionable: fail-closed,
    so a genuinely silent failure that was dropped is NOT blanket-ignored.
    That is why the COALESCE-to-'unclassified' sits INSIDE the THEN branch:
    a scalar subquery with zero matching rows returns SQL NULL, and an outer
    COALESCE(outcome, CASE...THEN (subquery)...) would propagate that NULL
    straight through and drop the row from every actionable FILTER (the
    exact bug Grok's cross-vendor review caught before merge). The e.id
    tie-break keeps nearest-match deterministic when two events sit at the
    same distance. The subject regex guard keeps the ::int cast safe on
    unexpected subject formats.
    """
    return f"""CASE
  WHEN {alias}.outcome IS NOT NULL THEN {alias}.outcome
  WHEN {alias}.alert_type = 'reconcile_mismatch' AND {alias}.delivery_action = 'drop'
    AND {alias}.subject_id ~ '^[0-9]+:' THEN COALESCE((
    SELECT CASE
             WHEN e.action_taken = 'alert_suppressed_db_lag' THEN 'benign_close_lag'
             WHEN e.action_taken = 'alert_skipped_forward_test' AND e.reason ~ 'db_pos=-?[1-9][0-9]* nt_pos=0$' THEN 'benign_close_lag'
             WHEN e.action_taken = 'alert_skipped_forward_test' THEN 'expected_suppressed'
             ELSE 'unclassified'
           END
    FROM nt_rejection_events e
    WHERE e.event_type = 'position_mismatch'
      AND e.action_taken IN ('alert_skipped_forward_test', 'alert_suppressed_db_lag')
      AND e.strategy_id = (split_part({alias}.subject_id, ':', 1))::int
      AND e.instrument = split_part({alias}.subject_id, ':', 2)
      AND e.detected_at BETWEEN {alias}.fired_at::timestamp - interval '90 minutes'
                           AND {alias}.fired_at::timestamp + interval '90 minutes'
    ORDER BY (CASE WHEN e.detected_at > {alias}.fired_at::timestamp THEN e.detected_at - {alias}.fired_at::timestamp ELSE {alias}.fired_at::timestamp - e.detected_at END) ASC,
             e.id ASC
    LIMIT 1
  ), 'unclassified')
  ELSE 'unclassified'
END"""


def actionable_filter_sql(alias: str = "af") -> str:
    """WHERE/HAVING-fragment: rows that MAY be treated as unresolved failures.

    Semantics (fail-closed in every direction):
      * a STORED outcome escalates unless it is one of the six KNOWN
        non-actionable literals — an unknown future literal must escalate,
        never silently vanish (#1837's "only known literals are skipped"
        rule, which #1781 keeps);
      * a NULL (legacy) outcome goes through :func:`outcome_sql`'s read-time
        derivation and escalates only when that derivation cannot prove the
        row benign/expected — i.e. 'unclassified', which pages.
    """
    non_actionable = ", ".join(f"'{o}'" for o in NON_ACTIONABLE_OUTCOMES)
    derivation = outcome_sql(alias)
    return (
        f"CASE WHEN {alias}.outcome IS NOT NULL"
        f" THEN {alias}.outcome NOT IN ({non_actionable})"
        f" ELSE {derivation} IN ('actionable', 'unclassified') END"
    )


def resolution_suppression_sql(alias: str = "af") -> str:
    """SQL boolean: a lifecycle_resolved fire LATER than the last actionable fire.

    The resolution check reads the stored column directly: resolution rows are
    always written by the new code with an explicit outcome, so the
    legacy-derivation branch is intentionally NOT applied to ``res``. The
    inner max() uses :func:`actionable_filter_sql` — the SAME actionable
    predicate the aggregates use, so an unknown stored literal counts as
    last-actionable there too (a relapse after a resolve must re-file, never
    be suppressed). If there are no actionable fires at all, max() is NULL,
    ``>`` is NULL -> false -> no suppression: fail-closed.
    """
    actionable = actionable_filter_sql("act")
    return f"""EXISTS (
    SELECT 1 FROM alert_fires res
    WHERE res.alert_type = {alias}.alert_type
      AND res.subject_id = {alias}.subject_id
      AND res.outcome = 'lifecycle_resolved'
      AND res.fired_at > (
            SELECT max(act.fired_at) FROM alert_fires act
            WHERE act.alert_type = {alias}.alert_type
              AND act.subject_id = {alias}.subject_id
              AND {actionable}
          )
  )"""


def classify_legacy(
    alert_type: str,
    delivery_action: str,
    subject_id: str,
    fired_at: datetime,
    rejection_events: list[dict],
    *,
    stored_outcome: str | None = None,
) -> str:
    """Pure-Python mirror of :func:`outcome_sql` -- the executable spec.

    Same semantics as the SQL: a non-NULL ``stored_outcome`` short-circuits
    (mirrors the CASE's first branch); otherwise only dropped reconcile_mismatch
    rows with a ``^[0-9]+:`` subject derive, from the nearest rejection event
    inside the +/-90-minute window — same session-naive wall-clock base the
    SQL's ``fired_at::timestamp`` uses. ``rejection_events`` dicts carry
    action_taken, reason, detected_at (naive), strategy_id, instrument; an
    optional event_type key is honored ('position_mismatch') so callers may
    pass raw rows. Known divergence from the SQL: on an exact distance tie the
    SQL tie-breaks by ``e.id`` while this mirror keeps the first-listed event —
    production R1/R2 always classify through the SQL, so the mirror is the
    unit-test spec, not a second production path. Used by the unit tests as
    the spec the SQL must match.
    """
    if stored_outcome is not None:
        return stored_outcome
    if alert_type != "reconcile_mismatch" or delivery_action != "drop":
        return OUTCOME_UNCLASSIFIED
    if not _SUBJECT_GUARD.match(subject_id):
        return OUTCOME_UNCLASSIFIED

    strategy_id, _, instrument = subject_id.partition(":")
    if fired_at.tzinfo is not None:
        fired_naive = fired_at.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        fired_naive = fired_at

    best: tuple[timedelta, dict] | None = None
    for event in rejection_events:
        if event.get("event_type", "position_mismatch") != "position_mismatch":
            continue
        if event.get("action_taken") not in _MATCH_ACTIONS:
            continue
        if event.get("strategy_id") != int(strategy_id):
            continue
        if event.get("instrument") != instrument:
            continue
        delta = abs(event["detected_at"] - fired_naive)
        if delta > _MATCH_WINDOW:
            continue
        if best is None or delta < best[0]:
            best = (delta, event)

    if best is None:
        return OUTCOME_UNCLASSIFIED

    action = best[1]["action_taken"]
    if action == "alert_suppressed_db_lag":
        return OUTCOME_BENIGN_CLOSE_LAG
    if action == "alert_skipped_forward_test":
        if _BENIGN_CLOSE_LAG_REASON.search(best[1].get("reason") or ""):
            return OUTCOME_BENIGN_CLOSE_LAG
        return OUTCOME_EXPECTED_SUPPRESSED
    return OUTCOME_UNCLASSIFIED
