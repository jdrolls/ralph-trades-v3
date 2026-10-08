#!/usr/bin/env python3
"""Page for connected followers whose same-session copier fills go dark (#1057).

This monitor is read-only against trading state.  Its only writes are canonical
``alert_dedup`` bookkeeping performed by imported helpers.  A stale snapshot is
intentionally skipped: that is the #1055 disconnected-NinjaTrader condition,
not evidence of a broken copier pipeline.  An already-open finding whose only
reason for disappearing is that scope is stale is retained and reported as a
separate stale-scope exit; it is never called RESOLVED until fresh data proves
the follower healthy (#1888).

Three deliberate refinements to the raw issue wording are safety-critical:
* master activity uses the shared, subtractive copier-fill vocabulary rather than an
  allowlist that can silently lose newly classified strategy fills;
* the peer gate uses observed copy health (mirror fills), not snapshot freshness,
  because snapshots continue arriving during a pure copier outage;
* mirror attribution tolerates a bounded stamp-provenance skew (#1849): follower
  mirror stamps come from CrossTrade fill events while master stamps come from the
  order-pipeline ingest, so a real-time copy can be stamped tens of seconds BEFORE
  its master fill (measured −0.12s to −55.1s on 2026-09-10). Requiring
  ``master <= mirror`` turned that provenance skew into hours of false DARK and
  UNMATCHED_MIRROR pages while the copier was provably executing within one second.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

_SCRIPT_DIR = os.path.dirname(__file__)
sys.path.insert(0, _SCRIPT_DIR)
sys.path.insert(0, os.path.join(_SCRIPT_DIR, "..", "engine"))

from copier_fill_classes import MIRROR_CLASSIFICATION, master_fill_predicate

_ALERT_TYPE = "dark-follower-liveness"
_STALE_SCOPE_ALERT_TYPE = "dark-follower-liveness-stale-scope-exit"
_STALE_SCOPE_SUBJECT_PREFIX = "stale-scope:"
_WHOLE_HOST_SUBJECT_PREFIX = "__whole_copier_dark__"
_DEFAULT_STALE_MINUTES = 90
_DEFAULT_MIN_MASTER_FILLS = 1
_DEFAULT_REMINDER_MINUTES = 240
_DEFAULT_COVERAGE_FLOOR = 0.95
_DEFAULT_MIN_COVERAGE_SAMPLE = 4
_DEFAULT_SETTLE_SECONDS = 300
_DEFAULT_PAIR_WINDOW_SECONDS = 120
_DEFAULT_STAMP_SKEW_SECONDS = 60
_DEFAULT_COVERAGE_HISTORY_DAYS = 14
_DEFAULT_CLOSURE_SESSIONS = 5
_NEW_YORK = ZoneInfo("America/New_York")

# Non-terminal prop-follower statuses, verbatim from the two follower queries below.
# The prop_farm_accounts CHECK constraint's remaining values ('blown', 'closed') are
# terminal: a blown seat that already carries its status is not news (#2100).
_ACTIVE_FOLLOWER_STATUSES = (
    "eval", "eval_passed", "pa_pending", "pa_active", "funded", "payout_received",
)

# ── Follower-restriction detector (#2100, gotcha #87) ──────────────────────────
# A blown / locked prop account stays connected and keeps reporting snapshots, but
# its broker refuses every copied order. BX103090-09 rejected every Copied order for
# two weeks with nothing paging. This pass reads Rejected Copied order events.
_RESTRICTION_ALERT_TYPE = "dark-follower-liveness-restriction"
_RESTRICTION_SUBJECT_PREFIX = "restriction:"
# 7 days: BX103090-09's first two rejected entries were 5 days apart (09-25,
# 09-30); a 24h window would not have paged until 10-07. A seat marked blown drops
# out of scope, so the daily reminder stops once the operator confirms.
_DEFAULT_RESTRICTION_LOOKBACK_HOURS = 168
# Re-page a persisting restriction roughly once per day (1440 min).
_RESTRICTION_REMINDER_MINUTES = 1440
# Candidate (no native text) needs repeated entry rejections: one rejected market
# order is routinely explained by a transient price/session condition.
_RESTRICTION_CANDIDATE_MIN_MARKET_REJECTS = 2
# Broker text that PROVES the seat is locked: Rithmic/Bulenox blown accounts reject
# with "Order can be placed by administrators only"; Apex liquidation-only seats
# reject entries the same way (gotcha #87 family).
_RESTRICTION_REASON_PATTERNS = ("administrators only", "liquidation only")
# Broker text that explains a reject WITHOUT any account restriction. Any of these on
# a candidate's market rejects vetoes the candidate page.
_NON_RESTRICTION_REASON_PATTERNS = (
    "price must be",                 # "sell order stop price must be below trade price"
    "outside the price limits",      # "...current price is outside the price limits..."
    "no market data available",      # "There is no market data available to drive..."
)
_RESTRICTION_ROW_LIMIT = 5000


@dataclass(frozen=True)
class FollowerObservation:
    """One active follower and the bounded facts needed for pure evaluation.

    The legacy ``*_fills`` names now count logical broker orders: executions with
    the same nonblank ``order_id`` are one quantity-summed group, while a row with
    no order id remains a singleton (#1887). Mirror groups fall into THREE disjoint
    buckets, not two (#1371):

    * ``matched_mirror_fills`` — paired with a counted strategy master fill. Only
      these are copier coverage.
    * ``unmatched_mirror_fills`` — paired with NO master-account row at all. An
      unattributed order on a funded account; this is what alarms.
    * neither — paired only with a master row whose class is excluded from the
      strategy denominator (``pre_session_test`` and friends). The pre-market
      check's own test trade mirroring correctly lands here. It is not coverage
      and it is not an anomaly, so it must feed neither number.

    ``matched`` is therefore read from its own column rather than derived as
    ``own_mirror_fills - unmatched_mirror_fills``: that subtraction is only valid
    when the third bucket is empty, and it never is on a seat whose master runs a
    pre-session test.
    """

    account_name: str
    firm: str
    master_name: str
    snapshot_fresh: bool
    master_matched_fills: int
    own_mirror_fills: int
    matched_mirror_fills: int
    unmatched_mirror_fills: int


@dataclass(frozen=True)
class DarkFollowerFinding:
    """An isolated follower whose fresh copier path produced no mirror fill."""

    subject_id: str
    account_name: str
    firm: str
    master_name: str
    master_matched_fills: int


@dataclass(frozen=True)
class WholeHostFinding:
    """One aggregate condition when every qualifying follower is dark."""

    subject_id: str
    account_names: tuple[str, ...]


@dataclass(frozen=True)
class PartialCoverageFinding:
    """A fresh follower whose copier filled too little of proven master work."""

    subject_id: str
    account_name: str
    firm: str
    master_name: str
    master_matched_fills: int
    own_mirror_fills: int
    matched_mirror_fills: int
    unmatched_mirror_fills: int
    coverage: float


@dataclass(frozen=True)
class UnmatchedMirrorFinding:
    """A mirror fill with no nearby same-instrument row on the master account.

    Deliberately keyed on the ABSENCE of any master row, not on the absence of a
    counted strategy fill: a mirror of the master's pre-session test is attributed
    work, and alarming on it pages a human about a healthy copier every session.
    """

    subject_id: str
    account_name: str
    firm: str
    master_name: str
    own_mirror_fills: int
    unmatched_mirror_fills: int


@dataclass(frozen=True)
class StaleScopeExit:
    """An open finding temporarily left unverifiable by a stale snapshot (#1888)."""

    subject_id: str
    original_subject_id: str
    account_names: tuple[str, ...]


@dataclass(frozen=True)
class RejectedCopyRow:
    """One Rejected ``Copied`` order event on a non-terminal prop follower (#2100)."""

    account_name: str
    firm: str
    order_type: str
    native_reason: Optional[str]
    nt_time: datetime


@dataclass(frozen=True)
class FollowerRestrictionFinding:
    """A follower whose broker is refusing copied orders (gotcha #87 family)."""

    subject_id: str
    account_name: str
    firm: str
    classification: str  # "confirmed" | "candidate"
    reject_count: int
    market_reject_count: int
    first_reject_at: datetime
    last_reject_at: datetime
    sample_native_reason: Optional[str]


@dataclass(frozen=True)
class CoverageHistoryRow:
    """One settled 09:30 ET-session logical-order aggregate for the history report."""

    account_name: str
    master_name: str
    session_date: date
    master_fills: int
    mirror_fills: int
    matched_fills: int
    unmatched_mirror_fills: int


@dataclass(frozen=True)
class DarkFollowerEvaluation:
    """Pure result carrying findings plus all required SUMMARY counts."""

    isolated_findings: tuple[DarkFollowerFinding, ...]
    whole_host_finding: Optional[WholeHostFinding]
    partial_findings: tuple[PartialCoverageFinding, ...]
    unmatched_findings: tuple[UnmatchedMirrorFinding, ...]
    followers_checked: int
    findings: int
    ok: int
    skipped_stale: int
    whole_host: bool
    partial_coverage: int
    unmatched_mirror: int


def _to_aware_utc(value: datetime) -> datetime:
    """Treat a defensive naive DB timestamp as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def whole_host_subject_id(account_names: Sequence[str]) -> str:
    """Return the MEMBERSHIP-KEYED alert_dedup subject for a whole-host dark finding.

    This subject used to be the bare ``__whole_copier_dark__`` constant, which made
    the dedup key invariant to WHICH followers were dark — so once any whole-host
    page had fired, a follower JOINING the dark set could not re-page until the
    240-minute reminder elapsed. On 2026-08-07 that swallowed a money-path outage
    (#1502): the first page fired 14:31Z for one follower, funded Bulenox follower
    BX-M103090050562 went dark at 16:45Z mid-trade (strategy 913 / position 13821 —
    3 master fills, 0 mirror fills, source -$530 vs mirror $0), and every 15-minute
    run in between classified `suppressed`. The newly-unprotected seat was named in
    a page only at ~18:31Z, ~1h46m after it went dark and long after the position
    had opened and closed unmirrored; the next-day post-market audit found it first.

    Keying on the sorted dark membership leaves a STABLE outage deduped exactly as
    before (same set -> same subject -> same suppress/reminder cadence) while making
    any change to the dark set page immediately. The superseded subject is
    auto-acknowledged by ``run()``'s existing resolve loop, so a membership change
    surfaces as one ``RESOLVED`` plus one ``ALARM`` naming the new set. Set changes
    on the money path are exactly the event a human must see, so re-paging on a
    shrinking set too is deliberate, not an accident of the encoding.
    """
    return f"{_WHOLE_HOST_SUBJECT_PREFIX}:{','.join(sorted(account_names))}"


def _session_date_sql(alias: str) -> str:
    """Return the 09:30 ET session key for an ``nt_executions`` table alias."""
    local_time = f"({alias}.nt_time AT TIME ZONE 'America/New_York')"
    return (
        "(CASE WHEN " + local_time + "::time >= TIME '09:30' "
        "THEN " + local_time + "::date "
        "ELSE (" + local_time + "::date - 1) END)"
    )


def _logical_order_key_sql(alias: str) -> str:
    """Return a collision-safe key that groups executions from one broker order.

    ``order_id`` is populated on the production feed, but remains nullable in the
    schema.  A row without one stays a singleton keyed by its unique execution id;
    it can retain the old exact-row attribution, but multiple anonymous partials
    can never be combined into a possibly unrelated order.
    """
    return (
        f"CASE WHEN NULLIF(BTRIM({alias}.order_id), '') IS NOT NULL "
        f"THEN 'order:' || BTRIM({alias}.order_id) "
        f"ELSE 'execution:' || {alias}.execution_id END"
    )


def _group_attribution_predicate(master_alias: str, mirror_alias: str) -> str:
    """Return the conservative logical-order attribution predicate.

    Both aliases are same-order execution groups.  A follower order is explained
    only by a master order in the same session with the same instrument, side, and
    exact aggregate quantity.  Requiring the follower group's first and last fill
    stamps to fit the bounded skew-tolerant window prevents a far-later partial from
    hitching onto an otherwise plausible group (#1887).

    The forward bound is the copier execution lag. The backward bound (#1849)
    tolerates stamp-provenance skew — mirror stamps come from CrossTrade fill
    events, master stamps from the order-pipeline ingest, and the master stamp
    can lag the true fill by up to tens of seconds under load — without which a
    real-time copy is misread as an unattributed order and its master as dark.
    Exact *aggregate* quantity deliberately fails closed.  Same-order split fills
    may compose that total, but partial orders do not prove copier coverage.
    """
    return "\n                        AND ".join((
        f"{master_alias}.instrument = {mirror_alias}.instrument",
        f"{master_alias}.side = {mirror_alias}.side",
        f"{master_alias}.valid_quantity",
        f"{mirror_alias}.valid_quantity",
        f"{master_alias}.quantity = {mirror_alias}.quantity",
        f"{mirror_alias}.first_nt_time >= {master_alias}.first_nt_time - :stamp_skew",
        f"{mirror_alias}.last_nt_time <= {master_alias}.last_nt_time + :pair_window",
        f"{master_alias}.session_date = {mirror_alias}.session_date",
    ))


def session_start_for(now_utc: datetime) -> datetime:
    """Return the latest 09:30 America/New_York session boundary in UTC."""
    local_now = _to_aware_utc(now_utc).astimezone(_NEW_YORK)
    today_start = datetime.combine(local_now.date(), time(9, 30), tzinfo=_NEW_YORK)
    if local_now >= today_start:
        return today_start.astimezone(timezone.utc)
    return (today_start - timedelta(days=1)).astimezone(timezone.utc)


def evaluate_dark_followers(
    followers: list[FollowerObservation],
    min_master_fills: int,
    now_utc: datetime,
    session_start: datetime,
    *,
    coverage_floor: float = _DEFAULT_COVERAGE_FLOOR,
    min_coverage_sample: int = _DEFAULT_MIN_COVERAGE_SAMPLE,
) -> DarkFollowerEvaluation:
    """Evaluate fresh followers without touching the database or wall clock.

    ``now_utc`` and ``session_start`` are explicit clock inputs so callers and
    tests cannot accidentally change the same-session boundary while evaluating.
    They are intentionally validated even though counts were loaded by the DB
    layer: an invalid supplied clock must fail loudly, never silently widen a
    money-adjacent monitoring window.
    """
    if min_master_fills <= 0:
        raise ValueError("min_master_fills must be > 0")
    if not (0.0 < coverage_floor <= 1.0):
        raise ValueError("coverage_floor must be in (0.0, 1.0]")
    if min_coverage_sample <= 0:
        raise ValueError("min_coverage_sample must be > 0")
    if _to_aware_utc(now_utc) < _to_aware_utc(session_start):
        raise ValueError("now_utc must not precede session_start")

    skipped_stale = 0
    fresh_followers: list[FollowerObservation] = []
    qualifying: list[FollowerObservation] = []
    for follower in followers:
        if not follower.snapshot_fresh:
            skipped_stale += 1
        else:
            fresh_followers.append(follower)
            if follower.master_matched_fills >= min_master_fills:
                qualifying.append(follower)

    def matched(follower: FollowerObservation) -> int:
        # Read the measured column; do NOT subtract unmatched from the mirror total.
        # See FollowerObservation's three-bucket note (#1371).
        return follower.matched_mirror_fills

    dark = [follower for follower in qualifying if matched(follower) == 0]
    partial = tuple(
        PartialCoverageFinding(
            subject_id=f"coverage:{follower.account_name}",
            account_name=follower.account_name,
            firm=follower.firm,
            master_name=follower.master_name,
            master_matched_fills=follower.master_matched_fills,
            own_mirror_fills=follower.own_mirror_fills,
            matched_mirror_fills=matched(follower),
            unmatched_mirror_fills=follower.unmatched_mirror_fills,
            coverage=matched(follower) / follower.master_matched_fills,
        )
        for follower in qualifying
        if matched(follower) > 0
        and follower.master_matched_fills >= min_coverage_sample
        and matched(follower) / follower.master_matched_fills < coverage_floor
    )
    unmatched = tuple(
        UnmatchedMirrorFinding(
            subject_id=f"unmatched:{follower.account_name}",
            account_name=follower.account_name,
            firm=follower.firm,
            master_name=follower.master_name,
            own_mirror_fills=follower.own_mirror_fills,
            unmatched_mirror_fills=follower.unmatched_mirror_fills,
        )
        for follower in fresh_followers
        if follower.unmatched_mirror_fills > 0
    )
    # A partially-covered seat with a paired mirror fill still COUNTS AS PEER HEALTH here,
    # deliberately (#1371).
    # The whole-host consolidation answers one narrow question — "is the copier host
    # producing any fills at all?" — and a seat with matched fills answers it yes. Demoting
    # partial seats out of this set would make a single dark peer render as
    # WHOLE_COPIER_DARK while another seat is demonstrably mirroring: a false claim in the
    # page a human reads mid-incident, and a silent swap of the dedup subject from the
    # account name to __whole_copier_dark__. Partial coverage is reported as its own
    # additive finding instead; it never rewrites the dark-seat consolidation.
    healthy = [follower for follower in qualifying if matched(follower) >= 1]
    if dark and healthy:
        isolated = tuple(
            DarkFollowerFinding(
                subject_id=follower.account_name,
                account_name=follower.account_name,
                firm=follower.firm,
                master_name=follower.master_name,
                master_matched_fills=follower.master_matched_fills,
            )
            for follower in dark
        )
        whole_host_finding = None
    elif dark:
        isolated = ()
        # Sorted so the dedup subject and the paged account list agree, and so a
        # change in DB row order can never masquerade as a membership change (#1502).
        dark_accounts = tuple(sorted(follower.account_name for follower in dark))
        whole_host_finding = WholeHostFinding(
            subject_id=whole_host_subject_id(dark_accounts),
            account_names=dark_accounts,
        )
    else:
        isolated = ()
        whole_host_finding = None

    finding_count = (len(isolated) + (1 if whole_host_finding is not None else 0)
                     + len(partial) + len(unmatched))
    # Qualifying dark and partial followers are not OK; stale rows remain skipped.
    unhealthy_accounts = {follower.account_name for follower in dark}
    unhealthy_accounts.update(finding.account_name for finding in partial)
    unhealthy_accounts.update(finding.account_name for finding in unmatched)
    ok = len(followers) - skipped_stale - len(unhealthy_accounts)
    return DarkFollowerEvaluation(
        isolated_findings=isolated,
        whole_host_finding=whole_host_finding,
        partial_findings=partial,
        unmatched_findings=unmatched,
        followers_checked=len(followers),
        findings=finding_count,
        ok=ok,
        skipped_stale=skipped_stale,
        whole_host=whole_host_finding is not None,
        partial_coverage=len(partial),
        unmatched_mirror=len(unmatched),
    )


def _row_value(row: object, field: str) -> object:
    """Validate a SQLAlchemy row has the expected selected field."""
    mapping = getattr(row, "_mapping", None)
    if mapping is None or field not in mapping:
        raise RuntimeError(f"dark-follower query returned malformed row: missing {field}")
    return mapping[field]


def load_active_followers(
    account_name: Optional[str],
    stale_minutes: int,
    now_utc: datetime,
    session_start: datetime,
    *,
    settle_seconds: int = _DEFAULT_SETTLE_SECONDS,
    pair_window_seconds: int = _DEFAULT_PAIR_WINDOW_SECONDS,
    stamp_skew_seconds: int = _DEFAULT_STAMP_SKEW_SECONDS,
) -> list[FollowerObservation]:
    """Read active follower copy-health facts as bounded logical-order counts.

    SQLAlchemy's synchronous ``execute`` does not expose a portable per-query
    timeout here; the wrapper's ``timeout`` command bounds this process at 60s
    by default, and the query is restricted to the small active follower fleet.
    """
    if settle_seconds <= 0:
        raise ValueError("settle_seconds must be > 0")
    if pair_window_seconds <= 0:
        raise ValueError("pair_window_seconds must be > 0")
    if stamp_skew_seconds <= 0:
        raise ValueError("stamp_skew_seconds must be > 0")
    from sqlalchemy import text
    from src.database.connection import get_db

    account_clause = "AND pfa.account_name = :account_name" if account_name else ""
    logical_key = _logical_order_key_sql("ne")
    session_key = _session_date_sql("ne")
    query = text(f"""
        WITH active_followers AS (
            SELECT pfa.account_name,
                   COALESCE(pfa.firm, 'unknown') AS firm,
               -- EFFECTIVE sim-master account = COALESCE(broker_account_name, name),
               -- the same override the executor (executor.py:1314) and the sibling
               -- overnight_follower_heartbeat.py resolve. A seat with a
               -- broker_account_name override (e.g. sa.name='SimCT-Apex-3' but
               -- broker='SimCT-Apex3', the documented name quirk) records its master
               -- fills in nt_executions under the BROKER name; matching on sa.name
               -- alone would read ZERO master fills, never qualify, and silently
               -- exclude that live seat from dark-follower monitoring forever (fail-OPEN).
                   COALESCE(sa.broker_account_name, sa.name) AS master_name,
                   latest_snapshot.received_at
              FROM prop_farm_accounts pfa
              JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
              LEFT JOIN nt_latest_account_snapshots latest_snapshot
                ON latest_snapshot.account_name = pfa.account_name
             WHERE pfa.status IN ('eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received')
               AND pfa.account_name IS NOT NULL
               {account_clause}
        ),
        relevant_accounts AS (
            SELECT account_name FROM active_followers
            UNION
            SELECT master_name FROM active_followers
        ),
        -- One broker order can produce multiple nt_executions rows.  Aggregate
        -- only within a stable account/order/instrument/side/session identity;
        -- an absent order_id deliberately leaves each execution as a singleton.
        master_groups AS (
            SELECT ne.account,
                   ne.instrument,
                   ne.side,
                   {logical_key} AS logical_order_key,
                   {session_key} AS session_date,
                   SUM(ne.quantity)::bigint AS quantity,
                   BOOL_AND(ne.quantity > 0) AS valid_quantity,
                   -- Classification is conceptually order-level.  If one partial
                   -- carries a counted class, an excluded/missing-class sibling
                   -- must not erase the whole master order and skip the dark gate.
                   BOOL_OR({master_fill_predicate()}) AS is_counted_master,
                   MIN(ne.nt_time) AS first_nt_time,
                   MAX(ne.nt_time) AS last_nt_time
              FROM nt_executions ne
              JOIN relevant_accounts ra ON ra.account_name = ne.account
             WHERE ne.nt_time >= :session_start
             GROUP BY ne.account, ne.instrument, ne.side,
                      {logical_key}, {session_key}
        ),
        mirror_groups AS (
            SELECT ne.account,
                   ne.instrument,
                   ne.side,
                   {logical_key} AS logical_order_key,
                   {session_key} AS session_date,
                   SUM(ne.quantity)::bigint AS quantity,
                   BOOL_AND(ne.quantity > 0) AS valid_quantity,
                   MIN(ne.nt_time) AS first_nt_time,
                   MAX(ne.nt_time) AS last_nt_time
              FROM nt_executions ne
              JOIN active_followers af ON af.account_name = ne.account
             WHERE ne.classification = '{MIRROR_CLASSIFICATION}'
               AND ne.nt_time >= :session_start
             GROUP BY ne.account, ne.instrument, ne.side,
                      {logical_key}, {session_key}
        )
        SELECT af.account_name,
               af.firm,
               af.master_name,
               af.received_at,
               master_fills.fill_count AS master_matched_fills,
               mirror_fills.fill_count AS own_mirror_fills,
               matched_mirror_fills.fill_count AS matched_mirror_fills,
               unmatched_mirror_fills.fill_count AS unmatched_mirror_fills
          FROM active_followers af
          LEFT JOIN LATERAL (
              SELECT COUNT(*)::integer AS fill_count
                FROM master_groups mg
               WHERE mg.account = af.master_name
                 AND mg.is_counted_master
                 -- A master can arrive before its follower mirror; wait for the
                 -- measured ingestion/copy lag before scoring coverage (#1371).
                 AND mg.last_nt_time <= :settle_cutoff
          ) master_fills ON TRUE
          LEFT JOIN LATERAL (
              SELECT COUNT(*)::integer AS fill_count
                FROM mirror_groups mg
               WHERE mg.account = af.account_name
                 -- Only settled mirrors belong in the denominator. A mirror newer
                 -- than the lag cutoff is still waiting for its master attribution.
                 AND mg.last_nt_time <= :settle_cutoff
          ) mirror_fills ON TRUE
          -- COVERAGE numerator: logical mirror orders paired with at least one
          -- COUNTED strategy master order.  A mirror of an excluded-
          -- class master leg (pre_session_test) belongs to neither this bucket nor
          -- the unattributed one (#1371); a partial group stays fail-closed. EXISTS
          -- preserves the pre-#1887 behavior when same-shape master orders overlap.
          LEFT JOIN LATERAL (
              SELECT COUNT(*)::integer AS fill_count
                FROM mirror_groups mg
               WHERE mg.account = af.account_name
                 AND mg.last_nt_time <= :settle_cutoff
                 AND EXISTS (
                     SELECT 1 FROM master_groups m
                      WHERE m.account = af.master_name
                        AND m.is_counted_master
                        AND m.last_nt_time <= :settle_cutoff
                        AND {_group_attribution_predicate("m", "mg")}
                 )
          ) matched_mirror_fills ON TRUE
          -- ANOMALY bucket: logical mirror orders with NO master-account order of
          -- ANY class nearby. The absence of an is_counted_master filter is the
          -- whole point — a pre-session test mirror is explained and must not alarm.
          LEFT JOIN LATERAL (
              SELECT COUNT(*)::integer AS fill_count
                FROM mirror_groups mg
               WHERE mg.account = af.account_name
                 AND mg.last_nt_time <= :settle_cutoff
                 AND NOT EXISTS (
                     SELECT 1 FROM master_groups m
                      WHERE m.account = af.master_name
                        AND {_group_attribution_predicate("m", "mg")}
                 )
          ) unmatched_mirror_fills ON TRUE
         ORDER BY af.account_name
    """)
    params: dict[str, object] = {
        "session_start": _to_aware_utc(session_start),
        "settle_cutoff": _to_aware_utc(now_utc) - timedelta(seconds=settle_seconds),
        "pair_window": timedelta(seconds=pair_window_seconds),
        "stamp_skew": timedelta(seconds=stamp_skew_seconds),
    }
    if account_name:
        params["account_name"] = account_name
    with get_db() as db:
        rows = db.execute(query, params).fetchall()

    observations: list[FollowerObservation] = []
    for row in rows:
        name = _row_value(row, "account_name")
        firm = _row_value(row, "firm")
        master = _row_value(row, "master_name")
        received_at = _row_value(row, "received_at")
        master_count = _row_value(row, "master_matched_fills")
        mirror_count = _row_value(row, "own_mirror_fills")
        matched_count = _row_value(row, "matched_mirror_fills")
        unmatched_count = _row_value(row, "unmatched_mirror_fills")
        if not all(isinstance(value, str) and value for value in (name, firm, master)):
            raise RuntimeError("dark-follower query returned blank account, firm, or master")
        if received_at is not None and not isinstance(received_at, datetime):
            raise RuntimeError("dark-follower query returned non-datetime received_at")
        if (not isinstance(master_count, int) or isinstance(master_count, bool)
                or not isinstance(mirror_count, int) or isinstance(mirror_count, bool)
                or not isinstance(matched_count, int) or isinstance(matched_count, bool)
                or not isinstance(unmatched_count, int) or isinstance(unmatched_count, bool)
                or master_count < 0 or mirror_count < 0
                or matched_count < 0 or unmatched_count < 0):
            raise RuntimeError("dark-follower query returned invalid fill count")
        # matched and unmatched are disjoint subsets of the mirror total, so their
        # sum can never exceed it. A violation means the buckets overlap and the
        # coverage ratio is unsound — fail loudly rather than page on a bad number.
        if matched_count + unmatched_count > mirror_count:
            raise RuntimeError("dark-follower query returned unmatched fills above mirror fills")
        snapshot_fresh = (
            received_at is not None
            and (now_utc - _to_aware_utc(received_at)).total_seconds() <= stale_minutes * 60
        )
        observations.append(FollowerObservation(
            account_name=name,
            firm=firm,
            master_name=master,
            snapshot_fresh=snapshot_fresh,
            master_matched_fills=master_count,
            own_mirror_fills=mirror_count,
            matched_mirror_fills=matched_count,
            unmatched_mirror_fills=unmatched_count,
        ))
    return observations


def load_coverage_history(
    account_name: Optional[str], days: int, now_utc: datetime,
    *, pair_window_seconds: int = _DEFAULT_PAIR_WINDOW_SECONDS,
    stamp_skew_seconds: int = _DEFAULT_STAMP_SKEW_SECONDS,
) -> list[CoverageHistoryRow]:
    """Read settled 09:30 ET-session master/mirror order totals without bookkeeping.

    Every date operation uses the same calendar session key as mirror attribution:
    fills before 09:30 ET belong to the prior session.  In particular, a pre-09:30
    report run must include the prior active session rather than a partial new day.
    """
    if days <= 0:
        raise ValueError("days must be > 0")
    if pair_window_seconds <= 0:
        raise ValueError("pair_window_seconds must be > 0")
    if stamp_skew_seconds <= 0:
        raise ValueError("stamp_skew_seconds must be > 0")
    from sqlalchemy import text
    from src.database.connection import get_db

    account_clause = "AND pfa.account_name = :account_name" if account_name else ""
    # Keep bounds, SELECT, and GROUP BY on the precise 09:30 ET key. Converting the
    # session boundary back to New York yields the prior date before the new session
    # opens and remains correct across DST changes.
    session_key = _session_date_sql("ne")
    logical_key = _logical_order_key_sql("ne")
    last_date = session_start_for(now_utc).astimezone(_NEW_YORK).date()
    first_date = last_date - timedelta(days=days - 1)
    query = text(f"""
        WITH active_followers AS (
            SELECT pfa.account_name,
                   COALESCE(sa.broker_account_name, sa.name) AS master_name
              FROM prop_farm_accounts pfa
              JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
             WHERE pfa.status IN ('eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received')
               AND pfa.account_name IS NOT NULL
               {account_clause}
        ),
        relevant_accounts AS (
            SELECT account_name FROM active_followers
            UNION
            SELECT master_name FROM active_followers
        ),
        master_groups AS (
            SELECT ne.account,
                   ne.instrument,
                   ne.side,
                   {logical_key} AS logical_order_key,
                   {session_key} AS session_date,
                   SUM(ne.quantity)::bigint AS quantity,
                   BOOL_AND(ne.quantity > 0) AS valid_quantity,
                   BOOL_OR({master_fill_predicate()}) AS is_counted_master,
                   MIN(ne.nt_time) AS first_nt_time,
                   MAX(ne.nt_time) AS last_nt_time
              FROM nt_executions ne
              JOIN relevant_accounts ra ON ra.account_name = ne.account
             WHERE {session_key} >= :first_date
               AND {session_key} <= :last_date
             GROUP BY ne.account, ne.instrument, ne.side,
                      {logical_key}, {session_key}
        ),
        mirror_groups AS (
            SELECT ne.account,
                   ne.instrument,
                   ne.side,
                   {logical_key} AS logical_order_key,
                   {session_key} AS session_date,
                   SUM(ne.quantity)::bigint AS quantity,
                   BOOL_AND(ne.quantity > 0) AS valid_quantity,
                   MIN(ne.nt_time) AS first_nt_time,
                   MAX(ne.nt_time) AS last_nt_time
              FROM nt_executions ne
              JOIN active_followers af ON af.account_name = ne.account
             WHERE ne.classification = '{MIRROR_CLASSIFICATION}'
               AND {session_key} >= :first_date
               AND {session_key} <= :last_date
             GROUP BY ne.account, ne.instrument, ne.side,
                      {logical_key}, {session_key}
        )
        SELECT af.account_name,
               af.master_name,
               sessions.session_date,
               (SELECT COUNT(*)::integer FROM master_groups m
                 WHERE m.account = af.master_name
                   AND m.session_date = sessions.session_date
                   AND m.is_counted_master) AS master_fills,
               (SELECT COUNT(*)::integer FROM mirror_groups mg
                 WHERE mg.account = af.account_name
                   AND mg.session_date = sessions.session_date) AS mirror_fills,
               -- Coverage numerator: paired with at least one COUNTED logical
               -- strategy-master order (same EXISTS semantics as the live query).
               (SELECT COUNT(*)::integer FROM mirror_groups mg
                 WHERE mg.account = af.account_name
                   AND mg.session_date = sessions.session_date
                   AND EXISTS (
                       SELECT 1 FROM master_groups m
                        WHERE m.account = af.master_name
                          AND m.is_counted_master
                          AND {_group_attribution_predicate("m", "mg")}
                   )) AS matched_fills,
               -- Anomaly bucket: no master-account row of ANY class nearby. The
               -- missing classification filter is deliberate — see the live query.
               (SELECT COUNT(*)::integer FROM mirror_groups mg
                 WHERE mg.account = af.account_name
                   AND mg.session_date = sessions.session_date
                   AND NOT EXISTS (
                       SELECT 1 FROM master_groups m
                        WHERE m.account = af.master_name
                          AND {_group_attribution_predicate("m", "mg")}
                   )) AS unmatched_mirror_fills
          FROM active_followers af
          JOIN LATERAL (
              SELECT m.session_date FROM master_groups m
               WHERE m.account = af.master_name AND m.is_counted_master
              UNION
              SELECT mg.session_date FROM mirror_groups mg
               WHERE mg.account = af.account_name
          ) sessions ON TRUE
         ORDER BY af.account_name, sessions.session_date
    """)
    params: dict[str, object] = {
        "first_date": first_date,
        "last_date": last_date,
        "pair_window": timedelta(seconds=pair_window_seconds),
        "stamp_skew": timedelta(seconds=stamp_skew_seconds),
    }
    if account_name:
        params["account_name"] = account_name
    with get_db() as db:
        rows = db.execute(query, params).fetchall()

    history: list[CoverageHistoryRow] = []
    for row in rows:
        name = _row_value(row, "account_name")
        master = _row_value(row, "master_name")
        session_date = _row_value(row, "session_date")
        master_fills = _row_value(row, "master_fills")
        mirror_fills = _row_value(row, "mirror_fills")
        matched_fills = _row_value(row, "matched_fills")
        unmatched_mirror_fills = _row_value(row, "unmatched_mirror_fills")
        if not all(isinstance(value, str) and value for value in (name, master)):
            raise RuntimeError("coverage-history query returned blank account or master")
        if not isinstance(session_date, date) or isinstance(session_date, datetime):
            raise RuntimeError("coverage-history query returned invalid session_date")
        if (not isinstance(master_fills, int) or isinstance(master_fills, bool)
                or not isinstance(mirror_fills, int) or isinstance(mirror_fills, bool)
                or not isinstance(matched_fills, int) or isinstance(matched_fills, bool)
                or not isinstance(unmatched_mirror_fills, int) or isinstance(unmatched_mirror_fills, bool)
                or master_fills < 0 or mirror_fills < 0
                or matched_fills < 0 or unmatched_mirror_fills < 0):
            raise RuntimeError("coverage-history query returned invalid fill count")
        # Disjoint buckets — see the FollowerObservation note (#1371).
        if matched_fills + unmatched_mirror_fills > mirror_fills:
            raise RuntimeError("coverage-history query returned unmatched fills above mirror fills")
        if master_fills == 0 and mirror_fills == 0:
            # The HAVING clause already excludes this shape; keep the guard anyway so a
            # future query edit cannot silently feed an all-zero row into the closure
            # streak, where it would read as a session that failed rather than one that
            # never existed.
            continue
        history.append(CoverageHistoryRow(
            name, master, session_date, master_fills, mirror_fills,
            matched_fills, unmatched_mirror_fills,
        ))
    return history


def _coverage_history_lines(
    history: list[CoverageHistoryRow], days: int,
    closure_sessions: int = _DEFAULT_CLOSURE_SESSIONS,
    coverage_floor: float = _DEFAULT_COVERAGE_FLOOR,
) -> list[str]:
    """Render the separate history contract without normal finding output."""
    if closure_sessions <= 0:
        raise ValueError("closure_sessions must be > 0")
    if not (0.0 < coverage_floor <= 1.0):
        raise ValueError("coverage_floor must be in (0.0, 1.0]")
    lines = []
    for row in history:
        matched_fills = row.matched_fills
        coverage = "n/a" if row.master_fills == 0 else f"{matched_fills / row.master_fills:.2f}"
        lines.append(
            "COVERAGE_HISTORY "
            f"account={row.account_name} master={row.master_name} date={row.session_date.isoformat()} "
            f"master_fills={row.master_fills} mirror_fills={row.mirror_fills} "
            f"matched_fills={matched_fills} unmatched={row.unmatched_mirror_fills} coverage={coverage}"
        )
    closure_met = 0
    accounts = sorted({row.account_name for row in history})
    for account_name in accounts:
        rows = sorted(
            (row for row in history if row.account_name == account_name),
            key=lambda row: row.session_date,
            reverse=True,
        )
        streak = 0
        first_failing_date: Optional[date] = None
        for row in rows:
            matched_fills = row.matched_fills
            coverage = 0.0 if row.master_fills == 0 else matched_fills / row.master_fills
            if (row.master_fills > 0 and coverage >= coverage_floor
                    and row.unmatched_mirror_fills == 0):
                streak += 1
                if streak >= closure_sessions:
                    break
            else:
                first_failing_date = row.session_date
                break
        met = streak >= closure_sessions
        if met:
            closure_met += 1
        failing_date = "none" if met else (
            first_failing_date.isoformat() if first_failing_date is not None else "none"
        )
        lines.append(
            "CLOSURE_VERDICT "
            f"account={account_name} required={closure_sessions} streak={streak} "
            f"floor={coverage_floor:.2f} verdict={'met' if met else 'not-met'} "
            f"first_failing_date={failing_date}"
        )
    lines.append(
        f"SUMMARY: coverage_history rows={len(history)} accounts={len(accounts)} days={days} "
        f"closure_met={closure_met} errors=0"
    )
    return lines


def _dedup_helpers() -> tuple[object, object, object, object]:
    """Lazily import the existing canonical dedup bookkeeping helpers."""
    from src.live._alert_dedup import (
        acknowledge_sync,
        classify_fire_sync,
        list_open_subjects_sync,
        record_fire_sync,
    )
    return classify_fire_sync, record_fire_sync, list_open_subjects_sync, acknowledge_sync


def stale_scope_subject_id(original_subject_id: str) -> str:
    """Return the separate edge-dedup key for a stale-scope transition (#1888)."""
    if not isinstance(original_subject_id, str) or not original_subject_id:
        raise ValueError("original_subject_id must be a non-empty string")
    return f"{_STALE_SCOPE_SUBJECT_PREFIX}{original_subject_id}"


def _subject_account_names(subject_id: str) -> tuple[str, ...]:
    """Extract the follower account scope represented by an alert subject.

    Account-level findings use either a bare account, ``coverage:account``, or
    ``unmatched:account``.  Whole-host subjects carry their sorted membership
    after the prefix.  The legacy bare whole-host key has no membership, so an
    empty tuple deliberately means "unknown scope" and is handled fail-safe by
    the caller when stale rows exist.
    """
    if not isinstance(subject_id, str) or not subject_id:
        return ()
    if subject_id.startswith(f"{_STALE_SCOPE_SUBJECT_PREFIX}"):
        subject_id = subject_id[len(_STALE_SCOPE_SUBJECT_PREFIX):]
    if subject_id.startswith(f"{_WHOLE_HOST_SUBJECT_PREFIX}:"):
        members = subject_id.split(":", 1)[1]
        return tuple(account for account in members.split(",") if account)
    if subject_id == _WHOLE_HOST_SUBJECT_PREFIX:
        return ()
    for prefix in ("coverage:", "unmatched:"):
        if subject_id.startswith(prefix):
            account = subject_id[len(prefix):]
            return (account,) if account else ()
    return (subject_id,)


def _subject_is_stale_scoped(subject_id: str, stale_accounts: set[str]) -> bool:
    """Whether an open subject cannot be resolved because its follower is stale."""
    scope = _subject_account_names(subject_id)
    # The old bare whole-host subject predates membership-keyed subjects and
    # cannot identify its account set.  If any active follower is stale, retain
    # it rather than fabricating a RESOLVED event from incomplete scope data.
    return bool(set(scope) & stale_accounts) or (
        subject_id == _WHOLE_HOST_SUBJECT_PREFIX and bool(stale_accounts)
    )


def _reason_matches(reason: Optional[str], patterns: Sequence[str]) -> bool:
    """Case-insensitive substring match of broker native text against patterns."""
    if not reason:
        return False
    folded = " ".join(reason.split()).casefold()
    return any(pattern.casefold() in folded for pattern in patterns)


def restriction_subject_id(classification: str, account_name: str) -> str:
    """Dedup subject: one per account AND class, so candidate→confirmed re-pages."""
    return f"{_RESTRICTION_SUBJECT_PREFIX}{classification}:{account_name}"


def evaluate_follower_restrictions(
    rows: Sequence[RejectedCopyRow],
) -> tuple[FollowerRestrictionFinding, ...]:
    """Classify per-account rejected copied orders without DB or clock access.

    * confirmed — at least one reject's native text names an account restriction
      (``administrators only`` / ``liquidation only``).
    * candidate — at least ``_RESTRICTION_CANDIDATE_MIN_MARKET_REJECTS`` rejected
      Market (entry) copies that do not carry a known non-restriction
      explanation (benign rejects are excluded from the count, not a veto). NULL native text is unknown, not exculpatory:
      before the issue2100 addon is compiled every reason is NULL.
    """
    by_account: dict[str, list[RejectedCopyRow]] = {}
    for row in rows:
        by_account.setdefault(row.account_name, []).append(row)

    findings: list[FollowerRestrictionFinding] = []
    for account_name in sorted(by_account):
        account_rows = sorted(by_account[account_name], key=lambda r: _to_aware_utc(r.nt_time))
        restricted = [r for r in account_rows
                      if _reason_matches(r.native_reason, _RESTRICTION_REASON_PATTERNS)]
        # Benign market rejects (price/session/no-data) are dropped from the count
        # rather than vetoing the account: one earlier price-limit reject must not
        # hide a later run of unexplained entry rejections (Sol review, #2100).
        market = [r for r in account_rows
                  if (r.order_type or "").strip().lower() == "market"
                  and not _reason_matches(r.native_reason, _NON_RESTRICTION_REASON_PATTERNS)]
        if restricted:
            classification = "confirmed"
            sample = restricted[-1].native_reason
        elif len(market) >= _RESTRICTION_CANDIDATE_MIN_MARKET_REJECTS:
            classification = "candidate"
            sample = next((r.native_reason for r in reversed(market) if r.native_reason), None)
        else:
            continue
        findings.append(FollowerRestrictionFinding(
            subject_id=restriction_subject_id(classification, account_name),
            account_name=account_name,
            firm=account_rows[0].firm,
            classification=classification,
            reject_count=len(account_rows),
            market_reject_count=len(market),
            first_reject_at=_to_aware_utc(account_rows[0].nt_time),
            last_reject_at=_to_aware_utc(account_rows[-1].nt_time),
            sample_native_reason=sample,
        ))
    return tuple(findings)


def load_rejected_copies(
    account_name: Optional[str], lookback_hours: int, now_utc: datetime,
) -> list[RejectedCopyRow]:
    """Read Rejected ``Copied`` order events on non-terminal prop followers.

    Follower scope is the same ``prop_farm_accounts`` ⨝ ``sim_accounts`` join and
    non-terminal status set as ``load_active_followers``. Read-only.
    """
    if lookback_hours <= 0:
        raise ValueError("restriction lookback_hours must be > 0")
    from sqlalchemy import text
    from src.database.connection import get_db

    account_clause = "AND pfa.account_name = :account_name" if account_name else ""
    statuses = ", ".join(f"'{status}'" for status in _ACTIVE_FOLLOWER_STATUSES)
    query = text(f"""
        SELECT noe.account AS account_name,
               COALESCE(pfa.firm, 'unknown') AS firm,
               COALESCE(noe.order_type, '') AS order_type,
               noe.native_reason,
               noe.nt_time
          FROM nt_order_events noe
          JOIN prop_farm_accounts pfa ON pfa.account_name = noe.account
          JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
         WHERE noe.order_state = 'Rejected'
           AND BTRIM(noe.order_name) = 'Copied'
           AND noe.nt_time >= :since
           AND pfa.status IN ({statuses})
           {account_clause}
         ORDER BY noe.account, noe.nt_time
         LIMIT {_RESTRICTION_ROW_LIMIT + 1}
    """)
    params: dict[str, object] = {
        "since": _to_aware_utc(now_utc) - timedelta(hours=lookback_hours),
    }
    if account_name:
        params["account_name"] = account_name
    with get_db() as db:
        rows = db.execute(query, params).fetchall()
    # Fail closed on truncation: a silently capped result would drop later accounts
    # and the caller would acknowledge their open alerts as resolved (Sol review).
    if len(rows) > _RESTRICTION_ROW_LIMIT:
        raise RuntimeError(
            f"restriction query exceeded {_RESTRICTION_ROW_LIMIT} rows; refusing partial evaluation")

    result: list[RejectedCopyRow] = []
    for row in rows:
        name = _row_value(row, "account_name")
        firm = _row_value(row, "firm")
        order_type = _row_value(row, "order_type")
        reason = _row_value(row, "native_reason")
        nt_time = _row_value(row, "nt_time")
        if not isinstance(name, str) or not name or not isinstance(firm, str):
            raise RuntimeError("restriction query returned blank account or firm")
        if not isinstance(nt_time, datetime):
            raise RuntimeError("restriction query returned non-datetime nt_time")
        result.append(RejectedCopyRow(
            account_name=name, firm=firm, order_type=str(order_type or ""),
            native_reason=reason if isinstance(reason, str) and reason.strip() else None,
            nt_time=_to_aware_utc(nt_time),
        ))
    return result


def _restriction_pass(
    account_name: Optional[str], lookback_hours: int, now: datetime, dry_run: bool,
) -> dict[str, object]:
    """Run the #2100 detector in full isolation from the dark-follower evaluation.

    Any exception (missing column, DB error, dedup failure) is logged to stderr and
    reported as ``restriction_check_errors=1``; it never alters the dark-follower
    result or the process exit code.
    """
    result: dict[str, object] = {
        "restriction_findings": [],
        "restriction_suppressed_dedup": 0,
        "restriction_check_errors": 0,
        "restriction_lookback_hours": lookback_hours,
    }
    try:
        findings = evaluate_follower_restrictions(
            load_rejected_copies(account_name, lookback_hours, now))
        if dry_run:
            result["restriction_findings"] = list(findings)
            return result
        classify_fire, record_fire, list_open, acknowledge = _dedup_helpers()
        open_subjects = {
            subject for subject in list_open(_RESTRICTION_ALERT_TYPE)
            if isinstance(subject, str) and subject.startswith(_RESTRICTION_SUBJECT_PREFIX)
        }
        surfaced: list[FollowerRestrictionFinding] = []
        suppressed = 0
        for finding in findings:
            classification = classify_fire(
                _RESTRICTION_ALERT_TYPE, finding.subject_id, _RESTRICTION_REMINDER_MINUTES)
            if classification in ("new", "reminder"):
                surfaced.append(finding)
                record_fire(_RESTRICTION_ALERT_TYPE, finding.subject_id)
            elif classification == "suppressed":
                suppressed += 1
            else:
                raise RuntimeError(f"unexpected alert dedup classification: {classification!r}")
        # Silently close subjects whose rejects aged out of the window (or whose
        # account was marked terminal). A scoped diagnostic run may only close its
        # own account's subjects.
        current = {finding.subject_id for finding in findings}
        for subject_id in sorted(open_subjects - current):
            if account_name is not None and not subject_id.endswith(f":{account_name}"):
                continue
            acknowledge(_RESTRICTION_ALERT_TYPE, subject_id)
        result["restriction_findings"] = surfaced
        result["restriction_suppressed_dedup"] = suppressed
    except Exception as exc:  # Isolation contract: never break the dark-follower pass.
        print(f"dark-follower-liveness: restriction check failed (isolated): {exc!r}",
              file=sys.stderr)
        result["restriction_findings"] = []
        result["restriction_suppressed_dedup"] = 0
        result["restriction_check_errors"] = 1
    return result


def _restriction_line(finding: FollowerRestrictionFinding) -> str:
    """Render one WARNING-class page line with diagnosis, action, and confirm SQL."""
    first_date = finding.first_reject_at.astimezone(_NEW_YORK).date().isoformat()
    reason = (finding.sample_native_reason or "NULL (addon < issue2100 or no text)")
    reason = " ".join(reason.split())[:200]
    return (
        "⚠️ FOLLOWER_RESTRICTION: dark-follower-liveness "
        f"class={finding.classification} account={finding.account_name} firm={finding.firm} "
        f"rejected_copies={finding.reject_count} market_rejects={finding.market_reject_count} "
        f"first_reject={finding.first_reject_at.isoformat()} "
        f"last_reject={finding.last_reject_at.isoformat()} "
        f"native_reason=\"{reason}\" | meaning: gotcha #87 — broker refuses every copied "
        "order; the account is blown/locked (admin-only or liquidation-only), not a "
        f"permission problem | action: disarm the Apex Copier tab mirroring to {finding.account_name} "
        f"| confirm: UPDATE prop_farm_accounts SET status='blown', blown_date='{first_date}' "
        f"WHERE account_name='{finding.account_name}';"
    )


def run(
    stale_minutes: int,
    min_master_fills: int,
    reminder_minutes: int,
    dry_run: bool,
    account_name: Optional[str],
    now_utc: Optional[datetime] = None,
    *,
    coverage_floor: float = _DEFAULT_COVERAGE_FLOOR,
    min_coverage_sample: int = _DEFAULT_MIN_COVERAGE_SAMPLE,
    settle_seconds: int = _DEFAULT_SETTLE_SECONDS,
    pair_window_seconds: int = _DEFAULT_PAIR_WINDOW_SECONDS,
    stamp_skew_seconds: int = _DEFAULT_STAMP_SKEW_SECONDS,
    restriction_lookback_hours: int = _DEFAULT_RESTRICTION_LOOKBACK_HOURS,
) -> tuple[int, dict[str, object]]:
    """Load, evaluate, deduplicate, and return a JSON-ready monitor result."""
    now = _to_aware_utc(now_utc if now_utc is not None else datetime.now(timezone.utc))
    session_start = session_start_for(now)
    followers = load_active_followers(
        account_name, stale_minutes, now, session_start, settle_seconds=settle_seconds,
        pair_window_seconds=pair_window_seconds, stamp_skew_seconds=stamp_skew_seconds,
    )
    evaluation = evaluate_dark_followers(
        followers, min_master_fills, now, session_start,
        coverage_floor=coverage_floor, min_coverage_sample=min_coverage_sample,
    )
    current = list(evaluation.isolated_findings)
    if evaluation.whole_host_finding is not None:
        current.append(evaluation.whole_host_finding)
    current.extend(evaluation.partial_findings)
    current.extend(evaluation.unmatched_findings)
    current_subjects = {getattr(finding, "subject_id") for finding in current}

    surfaced: list[object] = []
    resolved: list[str] = []
    suppressed_dedup = 0
    stale_scope_suppressed = 0
    stale_scope_exits: list[StaleScopeExit] = []
    if dry_run:
        # Strict dry-run contract: no classify, record, list, or acknowledge call.
        surfaced = current
    else:
        classify_fire, record_fire, list_open, acknowledge = _dedup_helpers()
        # Take both snapshots before mutating either alert type.  The original
        # finding row is intentionally retained while its follower is stale;
        # this separate row is the durable edge state for the warning notice.
        open_subjects = set(list_open(_ALERT_TYPE))
        open_stale_scope_subjects = set(list_open(_STALE_SCOPE_ALERT_TYPE))
        stale_scope_subjects = {
            subject_id[len(_STALE_SCOPE_SUBJECT_PREFIX):]
            for subject_id in open_stale_scope_subjects
            if subject_id.startswith(_STALE_SCOPE_SUBJECT_PREFIX)
        }
        stale_accounts = {
            follower.account_name for follower in followers
            if not follower.snapshot_fresh
        }
        fresh_accounts = {
            follower.account_name for follower in followers
            if follower.snapshot_fresh
        }

        # A finding which was hidden during a stale interval gets one explicit
        # fresh-data edge on re-open.  Without this bypass, the preserved
        # original dedup row would classify the first unhealthy fresh run as
        # "suppressed" and the operator would never see the re-evaluation.
        stale_reopened_subjects = {
            subject_id for subject_id in current_subjects
            if stale_scope_subject_id(subject_id) in open_stale_scope_subjects
        }
        for finding in current:
            subject_id = getattr(finding, "subject_id")
            if subject_id in stale_reopened_subjects:
                surfaced.append(finding)
                record_fire(_ALERT_TYPE, subject_id)
            else:
                classification = classify_fire(_ALERT_TYPE, subject_id, reminder_minutes)
                if classification in ("new", "reminder"):
                    surfaced.append(finding)
                    record_fire(_ALERT_TYPE, subject_id)
                elif classification == "suppressed":
                    suppressed_dedup += 1
                else:
                    raise RuntimeError(f"unexpected alert dedup classification: {classification!r}")

        # Preserve every original incident whose affected follower is stale.
        # Emit one edge-deduped warning for each subject, without touching the
        # original row.  This keeps the eventual fresh re-open tied to the
        # same subject and prevents a false RESOLVED during an NT disconnect.
        for subject_id in sorted(open_subjects):
            if not _subject_is_stale_scoped(subject_id, stale_accounts):
                continue
            stale_id = stale_scope_subject_id(subject_id)
            stale_scope_subjects.add(subject_id)
            # Presence of the separate open row is the entire edge state.  Do
            # not apply reminder timing to a scope-transition notice: it must
            # fire once per stale interval and remain quiet until fresh data
            # closes the marker.  If listing dedup state fails open (returns an
            # empty set), a duplicate warning is safer than a missed warning.
            if stale_id not in open_stale_scope_subjects:
                scope = _subject_account_names(subject_id)
                stale_scope_exits.append(StaleScopeExit(
                    subject_id=stale_id,
                    original_subject_id=subject_id,
                    # For a membership-keyed whole-host subject, identify only
                    # the members whose snapshots actually went stale.  Naming
                    # every member would overstate the affected scope when a
                    # mixed fresh/stale fleet is being monitored.
                    account_names=(
                        tuple(sorted(set(scope) & stale_accounts))
                        if scope
                        else tuple(sorted(stale_accounts))
                    ),
                ))
                record_fire(_STALE_SCOPE_ALERT_TYPE, stale_id)
            else:
                stale_scope_suppressed += 1

        # A stale-scope row is closed only after every account in its subject
        # has appeared fresh in this run.  If the subject is unhealthy now,
        # the bypass above re-surfaces it; if it is absent, fresh data proves a
        # true recovery and only then may the original row be acknowledged.
        for subject_id in sorted(stale_scope_subjects):
            scope = _subject_account_names(subject_id)
            # The legacy pre-#1502 whole-host key has no encoded membership.
            # A full unfiltered run with a non-empty, entirely fresh active
            # fleet is the only safe proof boundary for retiring it.  A scoped
            # diagnostic run or empty fleet cannot make that claim.
            if not scope:
                if (subject_id != _WHOLE_HOST_SUBJECT_PREFIX
                        or account_name is not None or not followers or stale_accounts):
                    continue
                stale_id = stale_scope_subject_id(subject_id)
                if subject_id in open_subjects:
                    acknowledge(_ALERT_TYPE, subject_id)
                    resolved.append(subject_id)
                if stale_id in open_stale_scope_subjects:
                    acknowledge(_STALE_SCOPE_ALERT_TYPE, stale_id)
                continue
            if not set(scope).issubset(fresh_accounts):
                continue
            stale_id = stale_scope_subject_id(subject_id)
            if subject_id not in current_subjects:
                if subject_id in open_subjects:
                    acknowledge(_ALERT_TYPE, subject_id)
                    resolved.append(subject_id)
            if stale_id in open_stale_scope_subjects:
                acknowledge(_STALE_SCOPE_ALERT_TYPE, stale_id)

        # The normal resolve sweep remains for subjects that never entered
        # stale scope.  Stale-associated subjects are skipped until the fresh
        # proof above, even when their snapshot is still stale.
        for subject_id in sorted(open_subjects):
            if subject_id not in current_subjects:
                # A targeted diagnostic cannot prove anything about a
                # multi-account or unrelated subject omitted by its DB filter.
                # Leave such lifecycle rows untouched; only a full monitor run
                # may resolve them.
                scope = _subject_account_names(subject_id)
                if account_name is not None and (
                        not scope or not set(scope).issubset(fresh_accounts | stale_accounts)):
                    continue
                if (subject_id in stale_scope_subjects
                        or _subject_is_stale_scoped(subject_id, stale_accounts)):
                    continue
                acknowledge(_ALERT_TYPE, subject_id)
                resolved.append(subject_id)

    # #2100: runs only after the dark-follower pass completed, so a restriction
    # page is never dedup-recorded by a run whose output is then discarded by a
    # fail-closed error. _restriction_pass swallows its own failures.
    restriction = _restriction_pass(account_name, restriction_lookback_hours, now, dry_run)

    payload: dict[str, object] = {
        "followers_checked": evaluation.followers_checked,
        "findings": len(surfaced),
        "ok": evaluation.ok,
        "errors": 0,
        "skipped_stale": evaluation.skipped_stale,
        "whole_host": evaluation.whole_host,
        "partial_coverage": evaluation.partial_coverage,
        "unmatched_mirror": evaluation.unmatched_mirror,
        "coverage_floor": coverage_floor,
        "pair_window_seconds": pair_window_seconds,
        "stamp_skew_seconds": stamp_skew_seconds,
        "suppressed_dedup": suppressed_dedup,
        "stale_scope_suppressed": stale_scope_suppressed,
        "session_start": session_start.isoformat(),
        "surfaced": surfaced,
        "resolved": resolved,
        "stale_scope_exits": stale_scope_exits,
    }
    payload.update(restriction)
    return 0, payload


def _positive_int(value: str) -> Optional[int]:
    """Parse a positive CLI integer without an argparse pre-contract exit."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _unit_float(value: str) -> Optional[float]:
    """Parse a (0, 1] CLI ratio without an argparse pre-contract exit."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if 0.0 < parsed <= 1.0 else None


def _error(message: str) -> int:
    """Emit the fixed fail-closed producer contract exactly once."""
    print(f"🚨 ALARM: dark-follower-liveness ERROR (fail-closed): {message}")
    print("SUMMARY: followers_checked=0 findings=0 ok=0 errors=1")
    return 1


def _output_lines(payload: dict[str, object], include_json: bool) -> list[str]:
    """Build all producer lines before writing, preserving the one-SUMMARY contract."""
    session_start = payload["session_start"]
    lines: list[str] = []
    surfaced = payload["surfaced"]
    if not isinstance(surfaced, list):
        raise RuntimeError("internal payload has non-list surfaced findings")
    for finding in surfaced:
        if isinstance(finding, DarkFollowerFinding):
            lines.append(
                "🚨 ALARM: dark-follower-liveness DARK_FOLLOWER "
                f"account={finding.account_name} firm={finding.firm} "
                f"master={finding.master_name} master_fills={finding.master_matched_fills} "
                f"session_start={session_start}"
            )
        elif isinstance(finding, WholeHostFinding):
            lines.append(
                "🚨 ALARM: dark-follower-liveness WHOLE_COPIER_DARK "
                f"dark_count={len(finding.account_names)} "
                f"accounts={','.join(finding.account_names)} session_start={session_start}"
            )
        elif isinstance(finding, PartialCoverageFinding):
            lines.append(
                "🚨 ALARM: dark-follower-liveness PARTIAL_MIRROR_COVERAGE "
                f"account={finding.account_name} firm={finding.firm} "
                f"master={finding.master_name} master_fills={finding.master_matched_fills} "
                f"mirror_fills={finding.own_mirror_fills} matched_fills={finding.matched_mirror_fills} "
                f"unmatched={finding.unmatched_mirror_fills} coverage={finding.coverage:.2f} "
                f"floor={payload['coverage_floor']:.2f} session_start={session_start}"
            )
        elif isinstance(finding, UnmatchedMirrorFinding):
            lines.append(
                "🚨 ALARM: dark-follower-liveness UNMATCHED_MIRROR_FILLS "
                f"account={finding.account_name} firm={finding.firm} master={finding.master_name} "
                f"mirror_fills={finding.own_mirror_fills} unmatched={finding.unmatched_mirror_fills} "
                f"pair_window_s={payload['pair_window_seconds']} "
                f"stamp_skew_s={payload['stamp_skew_seconds']} session_start={session_start}"
            )
        else:
            raise RuntimeError("internal payload contained an unknown finding")
    resolved = payload["resolved"]
    if not isinstance(resolved, list) or not all(isinstance(item, str) for item in resolved):
        raise RuntimeError("internal payload has invalid resolved subjects")
    lines.extend(f"✅ RESOLVED: dark-follower-liveness account={subject_id}" for subject_id in resolved)
    stale_scope_exits = payload.get("stale_scope_exits", [])
    if not isinstance(stale_scope_exits, list):
        raise RuntimeError("internal payload has invalid stale_scope_exits")
    for notice in stale_scope_exits:
        if not isinstance(notice, StaleScopeExit):
            raise RuntimeError("internal payload contained an invalid stale-scope notice")
        lines.append(
            "⚠️ STALE_SCOPE_EXIT: dark-follower-liveness "
            f"subject={notice.original_subject_id} "
            f"accounts={','.join(notice.account_names)}"
        )
    restriction_findings = payload.get("restriction_findings", [])
    if not isinstance(restriction_findings, list):
        raise RuntimeError("internal payload has invalid restriction_findings")
    for restriction in restriction_findings:
        if not isinstance(restriction, FollowerRestrictionFinding):
            raise RuntimeError("internal payload contained an invalid restriction finding")
        lines.append(_restriction_line(restriction))
    summary = (f"SUMMARY: followers_checked={payload['followers_checked']} "
               f"findings={payload['findings']} ok={payload['ok']} errors={payload['errors']}")
    if payload["skipped_stale"]:
        summary += f" skipped_stale={payload['skipped_stale']}"
    if payload["whole_host"]:
        summary += " whole_host=1"
    if payload["partial_coverage"]:
        summary += f" partial_coverage={payload['partial_coverage']}"
    if payload["unmatched_mirror"]:
        summary += f" unmatched_mirror={payload['unmatched_mirror']}"
    if payload["suppressed_dedup"]:
        summary += f" suppressed_dedup={payload['suppressed_dedup']}"
    if payload.get("stale_scope_suppressed", 0):
        summary += f" stale_scope_suppressed={payload['stale_scope_suppressed']}"
    if stale_scope_exits:
        summary += f" stale_scope_exits={len(stale_scope_exits)}"
    if restriction_findings:
        summary += f" follower_restrictions={len(restriction_findings)}"
    if payload.get("restriction_suppressed_dedup", 0):
        summary += f" restriction_suppressed_dedup={payload['restriction_suppressed_dedup']}"
    if payload.get("restriction_check_errors", 0):
        summary += f" restriction_check_errors={payload['restriction_check_errors']}"
    lines.append(summary)
    if include_json:
        serializable = dict(payload)
        serializable["surfaced"] = [finding.__dict__ for finding in surfaced]
        serializable["stale_scope_exits"] = [notice.__dict__ for notice in stale_scope_exits]
        serializable["restriction_findings"] = [
            finding.__dict__ for finding in restriction_findings]
        lines.append(json.dumps(serializable, default=str))
    return lines


def main() -> int:
    """Parse CLI controls and map every orchestration exception to fail-closed."""
    parser = argparse.ArgumentParser(description="Detect connected dark copier followers (#1057).")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--coverage-history", action="store_true")
    parser.add_argument("--days", default=str(_DEFAULT_COVERAGE_HISTORY_DAYS))
    parser.add_argument("--min-master-fills", default=os.getenv(
        "DARK_FOLLOWER_MIN_MASTER_FILLS", str(_DEFAULT_MIN_MASTER_FILLS)))
    parser.add_argument("--stale-minutes", default=os.getenv(
        "DARK_FOLLOWER_STALE_MINUTES", str(_DEFAULT_STALE_MINUTES)))
    parser.add_argument("--reminder-minutes", default=str(_DEFAULT_REMINDER_MINUTES))
    parser.add_argument("--coverage-floor", default=os.getenv(
        "DARK_FOLLOWER_COVERAGE_FLOOR", str(_DEFAULT_COVERAGE_FLOOR)))
    parser.add_argument("--min-coverage-sample", default=os.getenv(
        "DARK_FOLLOWER_MIN_COVERAGE_SAMPLE", str(_DEFAULT_MIN_COVERAGE_SAMPLE)))
    parser.add_argument("--settle-seconds", default=os.getenv(
        "DARK_FOLLOWER_SETTLE_SECONDS", str(_DEFAULT_SETTLE_SECONDS)))
    parser.add_argument("--pair-window-seconds", default=os.getenv(
        "DARK_FOLLOWER_PAIR_WINDOW_SECONDS", str(_DEFAULT_PAIR_WINDOW_SECONDS)))
    parser.add_argument("--stamp-skew-seconds", default=os.getenv(
        "DARK_FOLLOWER_STAMP_SKEW_SECONDS", str(_DEFAULT_STAMP_SKEW_SECONDS)))
    parser.add_argument("--closure-sessions", default=os.getenv(
        "DARK_FOLLOWER_CLOSURE_SESSIONS", str(_DEFAULT_CLOSURE_SESSIONS)))
    parser.add_argument("--restriction-lookback-hours", default=os.getenv(
        "DARK_FOLLOWER_RESTRICTION_LOOKBACK_HOURS", str(_DEFAULT_RESTRICTION_LOOKBACK_HOURS)))
    parser.add_argument("--account-name", default=None)
    args = parser.parse_args()

    if os.getenv("DARK_FOLLOWER_LIVENESS_ENABLED") == "0":
        print("SUMMARY: followers_checked=0 findings=0 ok=0 errors=0 (disabled)")
        return 0

    stale_minutes = _positive_int(args.stale_minutes)
    min_master_fills = _positive_int(args.min_master_fills)
    reminder_minutes = _positive_int(args.reminder_minutes)
    coverage_floor = _unit_float(args.coverage_floor)
    min_coverage_sample = _positive_int(args.min_coverage_sample)
    settle_seconds = _positive_int(args.settle_seconds)
    pair_window_seconds = _positive_int(args.pair_window_seconds)
    stamp_skew_seconds = _positive_int(args.stamp_skew_seconds)
    closure_sessions = _positive_int(args.closure_sessions)
    days = _positive_int(args.days)
    restriction_lookback_hours = _positive_int(args.restriction_lookback_hours)
    if (stale_minutes is None or min_master_fills is None or reminder_minutes is None
            or coverage_floor is None or min_coverage_sample is None
            or settle_seconds is None or pair_window_seconds is None
            or stamp_skew_seconds is None
            or closure_sessions is None or days is None
            or restriction_lookback_hours is None):
        return _error("invalid config (positive integers and coverage floor in (0, 1] required)")

    try:
        if args.coverage_history:
            # This report is deliberately before run(): it never consults or mutates
            # alert_dedup, even if --dry-run was supplied alongside it.
            lines = _coverage_history_lines(
                load_coverage_history(
                    args.account_name, days, datetime.now(timezone.utc),
                    pair_window_seconds=pair_window_seconds,
                    stamp_skew_seconds=stamp_skew_seconds,
                ),
                days, closure_sessions, coverage_floor,
            )
        else:
            _, payload = run(
                stale_minutes, min_master_fills, reminder_minutes, args.dry_run, args.account_name,
                coverage_floor=coverage_floor, min_coverage_sample=min_coverage_sample,
                settle_seconds=settle_seconds, pair_window_seconds=pair_window_seconds,
                stamp_skew_seconds=stamp_skew_seconds,
                restriction_lookback_hours=restriction_lookback_hours,
            )
            lines = _output_lines(payload, args.json)
    except Exception as exc:  # Monitoring cannot prove safety after any read failure.
        return _error(str(exc))

    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
