"""Fail-closed #1660 finality reconciliation for accepted CrossTrade entries.

This worker reads only persisted NT evidence and updates only Ralph's local order
record.  It never calls CrossTrade, NinjaTrader, a broker, or any order API.
Transport acceptance is deliberately excluded as fill evidence.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import psycopg2
import psycopg2.extras

DB_DSN = os.environ.get("RALPH_DB_DSN", "dbname=ralph user=ralph password=ralph host=localhost")
SETTLEMENT_SECONDS = max(1, int(os.environ.get("RALPH_NT_FINALITY_SETTLEMENT_SECONDS", "300")))
MATCH_WINDOW_SECONDS = max(1, int(os.environ.get("RALPH_NT_FINALITY_MATCH_WINDOW_SECONDS", "120")))
CLOCK_SKEW_SECONDS = max(0, int(os.environ.get("RALPH_NT_FINALITY_CLOCK_SKEW_SECONDS", "30")))
RETENTION_DAYS = max(1, int(os.environ.get("RALPH_NT_FINALITY_RETENTION_DAYS", "90")))
PURGE_BATCH_SIZE = min(10_000, max(1, int(os.environ.get("RALPH_NT_FINALITY_PURGE_BATCH_SIZE", "1000"))))
INTENT_BATCH_SIZE = min(1_000, max(2, int(os.environ.get("RALPH_NT_FINALITY_INTENT_BATCH_SIZE", "100"))))
# Keep a finite repair lane for persisted uncertainty, but reserve most of every
# pass for fresh accepted work. This prevents old unresolved rows from consuming
# the whole fixed batch forever while still revisiting them deterministically.
UNCERTAIN_REPAIR_BATCH_SIZE = min(
    INTENT_BATCH_SIZE - 1,
    max(1, int(os.environ.get("RALPH_NT_FINALITY_UNCERTAIN_REPAIR_BATCH_SIZE", str(max(1, INTENT_BATCH_SIZE // 5))))),
)
FRESH_INTENT_BATCH_SIZE = INTENT_BATCH_SIZE - UNCERTAIN_REPAIR_BATCH_SIZE
# Each selected intent gets at most this many persisted candidates of each kind.
# An extra row is deliberately read to turn truncation into uncertainty, never proof.
EVIDENCE_CANDIDATE_LIMIT = min(1_000, max(1, int(os.environ.get("RALPH_NT_FINALITY_EVIDENCE_CANDIDATE_LIMIT", "100"))))

log = logging.getLogger("nt-finality")

# nt-webhook is a hyphenated service directory and cannot be imported as a normal
# package. Load the repository's notification chokepoint from its fixed path once,
# rather than mutating sys.path at alert time. Tests can patch this module-level
# symbol, and a load failure is explicit/observable when an alert is attempted.
_NOTIFY_PATH = Path(__file__).resolve().parents[2] / "scripts" / "notify.py"
_NOTIFY_SPEC = importlib.util.spec_from_file_location("ralph_notify_chokepoint", _NOTIFY_PATH)
if _NOTIFY_SPEC is None or _NOTIFY_SPEC.loader is None:
    raise ImportError(f"cannot load notification chokepoint: {_NOTIFY_PATH}")
_notify_module = importlib.util.module_from_spec(_NOTIFY_SPEC)
sys.modules.setdefault("ralph_notify_chokepoint", _notify_module)
_NOTIFY_SPEC.loader.exec_module(_notify_module)
notify = _notify_module.notify

_MONTHS = {name: number for number, name in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1
)}
_CONTRACT_RE = re.compile(
    r"^\s*(?P<root>[A-Za-z0-9]+)\s+(?:"
    r"(?P<canonical_year>\d{4})-(?P<canonical_month>\d{2})|"
    r"(?P<numeric_month>\d{1,2})[-/]?(?P<numeric_year>\d{2,4})|"
    r"(?P<named_month>[A-Za-z]{3,9})[-\s]?(?P<named_year>\d{2,4})"
    r")\s*$"
)
_REASON_KEYS = ("native_reason", "reason", "error", "error_message", "message", "reject_reason")


@dataclass(frozen=True)
class Intent:
    id: str
    live_order_id: int
    account: str
    contract: str
    action: str
    quantity: int
    created_at: datetime
    status: str = "Sent"
    decision_fingerprint: str | None = None
    native_order_id: str | None = None
    enabled_alert_seat: bool = False
    # #2134: dated NT contract written pre-send in execution_dispatch_reservations.
    # Preferred over read-time resolution of ``contract`` when present.
    reserved_contract: str | None = None


@dataclass(frozen=True)
class Evidence:
    id: str
    kind: str  # fill | rejection
    account: str
    contract: str
    side: str
    quantity: int | None
    occurred_at: datetime
    reason: str | None = None
    decision_fingerprint: str | None = None
    native_order_id: str | None = None


@dataclass(frozen=True)
class Outcome:
    state: str  # pending | partial | filled | rejected | uncertain | ambiguous
    status: str | None
    reason: str | None
    evidence_ids: tuple[str, ...] = ()
    alert: bool = False
    # Only a proven native fill supplies this value. It is never reconciliation
    # time, and live_orders.filled_at is preserved if already populated.
    filled_at: datetime | None = None


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def resolved_contract(value: str | None) -> str | None:
    """Return the exact root/year/month contract identity, never a root alias.

    M2K SEP26 and M2K 09-26 are the same resolved contract.  M2K and RTY are
    intentionally *not* aliases: matching aliases would turn a contract mismatch
    into a fabricated finality claim.
    """
    match = _CONTRACT_RE.match(value or "")
    if not match:
        return None
    groups = match.groupdict()
    root = groups["root"]
    canonical_year = groups["canonical_year"]
    if canonical_year:
        # Canonical contracts are deliberately exact YYYY-MM.  In particular,
        # accepting YYYY/MM or a one-digit month here would make malformed
        # source identities look equivalent to a persisted canonical identity.
        month = int(groups["canonical_month"])
        year_raw = canonical_year
    elif groups["numeric_month"]:
        month = int(groups["numeric_month"])
        year_raw = groups["numeric_year"]
    else:
        month = _MONTHS.get((groups["named_month"] or "")[:3].upper())
        year_raw = groups["named_year"]
    if month is None or month < 1 or month > 12 or not year_raw:
        return None
    year = int(year_raw)
    if year < 100:
        year += 2000
    if year < 2000 or year > 2099:
        return None
    return f"{root.upper()} {year:04d}-{month:02d}"


_CONTINUOUS_CONTRACT_RE = re.compile(r"^[A-Z0-9]+\.v\.0$")
_ENGINE_DIR = Path(__file__).resolve().parents[2] / "engine"


def _production_instrument_for_nt():
    """Return the PRODUCTION continuous→dated resolver (gotcha #115).

    ``src.crosstrade.trading._instrument_for_nt`` is the exact helper the
    executor uses at send time; front-month logic is never reimplemented here.
    Loaded lazily (only when a continuous ID is seen) so module import stays
    dependency-free; tests patch this function. The reconciler runs from the
    repo root with the engine venv, so engine/ is appended (never prepended) to
    sys.path once if the package is not already importable.
    """
    module = sys.modules.get("src.crosstrade.trading")
    if module is None:
        engine_dir = str(_ENGINE_DIR)
        if engine_dir not in sys.path:
            sys.path.append(engine_dir)
        module = importlib.import_module("src.crosstrade.trading")
    return module._instrument_for_nt


def intent_resolved_contract(canonical: str | None, created_at: datetime | None) -> str | None:
    """Resolve a source intent's contract, including continuous IDs (#2113).

    Production intents store the CONTINUOUS id (e.g. ``ZF.v.0``). Those are
    resolved through the production resolver at the intent's own time, using
    the executor's send-time clock (naive UTC, as ``datetime.utcnow()`` is its
    default), then canonicalized by ``resolved_contract``. Dated identities pass
    through unchanged. Any import or resolution failure returns None (fail
    closed: no tuple match, no link).
    """
    direct = resolved_contract(canonical)
    if direct is not None:
        return direct
    text = (canonical or "").strip()
    if not _CONTINUOUS_CONTRACT_RE.match(text) or created_at is None:
        return None
    try:
        ref_date = _utc(created_at).replace(tzinfo=None)
        return resolved_contract(_production_instrument_for_nt()(text, ref_date=ref_date))
    except Exception as exc:  # noqa: BLE001 — unresolved identity is never a match
        log.warning(
            "intent_contract_unresolved: canonical=%s created_at=%s error_type=%s",
            text, created_at, type(exc).__name__,
        )
        return None


def intent_match_contract(intent: "Intent") -> str | None:
    """#2134: prefer the write-time reserved contract; fall back to read-time.

    ``execution_intents.canonical_contract`` keeps the continuous id; the
    reservation records the dated contract the executor resolved immediately
    before the send. An absent or unparseable reserved value falls back to the
    #2127 read-time resolver, never to a match.
    """
    reserved = resolved_contract(intent.reserved_contract) if intent.reserved_contract else None
    if reserved is not None:
        return reserved
    return intent_resolved_contract(intent.contract, intent.created_at)


def action_from_side(side: str | None) -> str | None:
    """Map an NT execution's resulting market position to a Ralph entry."""
    normalized = (side or "").strip().lower()
    if normalized in {"long", "buy"}:
        return "Buy"
    if normalized in {"short", "sell"}:
        return "Sell"
    return None


def action_from_native_order_action(order_action: str | None) -> str | None:
    """Map only NT *entry* OrderAction vocabulary to Ralph entry semantics.

    ``OrderAction.ToString()`` emits ``Buy``, ``SellShort``, ``Sell``, and
    ``BuyToCover``.  Only Buy and SellShort can be entries from a flat account.
    Sell and BuyToCover are exit vocabulary and must never be tuple-correlated
    to a source entry merely because their account, contract, and quantity fit.
    (#2113: a ``Sell`` rejection may still finalize an entry Sell, but only via
    an exact native-order-ID link; see ``_rejection_action_matches``.)
    """
    normalized = (order_action or "").strip().lower()
    if normalized == "buy":
        return "Buy"
    if normalized == "sellshort":
        return "Sell"
    return None


def _action_for_evidence(evidence: Evidence) -> str | None:
    return action_from_native_order_action(evidence.side) if evidence.kind == "rejection" else action_from_side(evidence.side)


def _native_order_id_linked(intent: Intent, evidence: Evidence) -> bool:
    """Return whether both sides carry the same exact NT-native order ID."""
    intent_order_id = _text(intent.native_order_id)
    return bool(intent_order_id and intent_order_id == _text(evidence.native_order_id))


def _rejection_action_matches(intent: Intent, evidence: Evidence) -> bool:
    """Admit #2113 ``Sell`` short-entry rejections only through a native-ID link.

    NT reports a CrossTrade short entry from a flat seat as ``Sell``, not
    ``SellShort`` (production 2026-10-08, ZF DEC26 on SimRalph-60). ``Sell`` is
    also exit vocabulary, so it is never admitted by tuple shape: only when the
    reconciler's strict rejection linker has already written this exact NT order
    ID onto the source intent. That linker admits only Market, OCO-free, fill-free
    native orders that are the unique candidate for exactly one source intent on
    a seat with no open position. ``BuyToCover`` remains excluded outright.
    """
    action = action_from_native_order_action(evidence.side)
    if action is not None:
        return action == intent.action
    return (
        intent.action == "Sell"
        and (evidence.side or "").strip().lower() == "sell"
        and _native_order_id_linked(intent, evidence)
    )


def normalize_native_reason(value: Any) -> str | None:
    """Keep an operator-readable native rejection reason without unbounded data."""
    if isinstance(value, dict):
        for key in _REASON_KEYS:
            if value.get(key) is not None:
                return normalize_native_reason(value[key])
        return None
    text = _text(value)
    if text is None:
        return None
    return " ".join(text.split())[:512]


def evidence_fingerprint(intent: Intent, outcome: Outcome) -> str:
    body = {
        "intent": intent.id,
        "state": outcome.state,
        "reason": outcome.reason,
        "evidence": list(outcome.evidence_ids),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def durable_identity_mismatch_reason(intent: Intent, evidence: Evidence) -> str | None:
    """Return an explicit conflict when a durable identity disagrees.

    Unlike a missing link, a known-but-different fingerprint or order ID is a
    persisted contradiction. It must remain observable rather than being folded
    into the ordinary missing-correlation repair path.
    """
    intent_fingerprint = _text(intent.decision_fingerprint)
    evidence_fingerprint = _text(evidence.decision_fingerprint)
    if intent_fingerprint and evidence_fingerprint and intent_fingerprint != evidence_fingerprint:
        return "native_decision_fingerprint_mismatch"
    intent_order_id = _text(intent.native_order_id)
    evidence_order_id = _text(evidence.native_order_id)
    if intent_order_id and evidence_order_id and intent_order_id != evidence_order_id:
        return "native_order_id_mismatch"
    return None


def has_durable_correlation(intent: Intent, evidence: Evidence) -> bool:
    """Require an exact source-to-native link before terminalizing an event.

    A same-account tuple is not source-order identity: an external/native order
    can share its account, contract, side, quantity, and time window. A fill or
    rejection is terminal only when the same decision fingerprint or NT order ID
    is present on both sides. Any concurrently-present durable value that
    disagrees vetoes the match.
    """
    intent_fingerprint = _text(intent.decision_fingerprint)
    evidence_fingerprint = _text(evidence.decision_fingerprint)
    intent_order_id = _text(intent.native_order_id)
    evidence_order_id = _text(evidence.native_order_id)
    if durable_identity_mismatch_reason(intent, evidence) is not None:
        return False
    return bool(
        (intent_fingerprint and evidence_fingerprint and intent_fingerprint == evidence_fingerprint)
        or (intent_order_id and evidence_order_id and intent_order_id == evidence_order_id)
    )


def _tuple_matches(intent: Intent, evidence: Evidence) -> bool:
    """Match non-identity fields only; never use this result as terminal proof."""
    if _text(intent.account) != _text(evidence.account):
        return False
    intent_contract = intent_match_contract(intent)
    if intent_contract is None or intent_contract != resolved_contract(evidence.contract):
        return False
    if evidence.kind == "rejection":
        if not _rejection_action_matches(intent, evidence):
            return False
    elif _action_for_evidence(evidence) != intent.action:
        return False
    if evidence.quantity is not None and (evidence.quantity <= 0 or evidence.quantity > intent.quantity):
        return False
    if evidence.kind == "rejection" and evidence.quantity is not None and evidence.quantity != intent.quantity:
        return False
    delta = abs((_utc(evidence.occurred_at) - _utc(intent.created_at)).total_seconds())
    return delta <= MATCH_WINDOW_SECONDS + CLOCK_SKEW_SECONDS


def evidence_matches(intent: Intent, evidence: Evidence) -> bool:
    """Strictly prove whether a native event can belong to one source intent."""
    if not _tuple_matches(intent, evidence):
        return False
    return has_durable_correlation(intent, evidence)


def finality_for_intent(intent: Intent, evidence: Iterable[Evidence], *, now: datetime) -> Outcome:
    """Compute one deterministic finality state without mutating external state.

    A fill is higher-priority than a settlement timeout; a rejection is only
    terminal when it has no admissible fill.  Collisions are explicit uncertainty,
    not an arbitrary first-row match.
    """
    evidence = list(evidence)
    matched = [event for event in evidence if evidence_matches(intent, event)]
    fills = [event for event in matched if event.kind == "fill"]
    rejections = [event for event in matched if event.kind == "rejection"]
    # Preserve tuple-shaped unlinked native events as observable uncertainty.
    # They may belong to another native order; treating either a fill or a
    # rejection as this source order's finality would fabricate finality. Exit
    # OrderAction vocabulary is excluded by _tuple_matches and therefore cannot
    # contaminate entry reconciliation; the sole #2113 exception (a Sell
    # rejection) requires the exact native order ID, so it is never uncorrelated.
    identity_mismatches = [
        event for event in evidence
        if _tuple_matches(intent, event)
        and durable_identity_mismatch_reason(intent, event) is not None
    ]
    uncorrelated_fills = [
        event for event in evidence
        if event.kind == "fill" and _tuple_matches(intent, event)
        and not has_durable_correlation(intent, event)
        and durable_identity_mismatch_reason(intent, event) is None
    ]
    uncorrelated_rejections = [
        event for event in evidence
        if event.kind == "rejection" and _tuple_matches(intent, event)
        and not has_durable_correlation(intent, event)
        and durable_identity_mismatch_reason(intent, event) is None
    ]
    total_filled = sum(event.quantity or 0 for event in fills)
    ids = tuple(sorted(event.id for event in matched))

    # A tuple-shaped receipt with a *known*, conflicting durable identity is
    # stronger than an absent link. Do not let another matched event hide it or
    # let the ordinary timeout path recast it as pending: operator resolution is
    # required before local finality can be trusted.
    if identity_mismatches:
        mismatch_reasons = {
            durable_identity_mismatch_reason(intent, event)
            for event in identity_mismatches
        }
        reason = (
            next(iter(mismatch_reasons))
            if len(mismatch_reasons) == 1
            else "native_durable_identity_conflict"
        )
        return Outcome(
            "ambiguous", "Uncertain", reason,
            tuple(sorted(event.id for event in matched + identity_mismatches)), True,
        )

    if total_filled > intent.quantity:
        return Outcome("ambiguous", "Uncertain", "native_fill_quantity_collision", ids, True)
    if total_filled == intent.quantity and total_filled > 0:
        reason = "native_fill_wins_over_rejection" if rejections else None
        # Split native executions complete only when the last admitted fill occurs.
        return Outcome(
            "filled", "Filled", reason, ids, False,
            max(_utc(event.occurred_at) for event in fills),
        )
    if fills and rejections:
        return Outcome("ambiguous", "Uncertain", "native_partial_fill_rejection_conflict", ids, True)
    if rejections and uncorrelated_fills:
        # #2113: a tuple-shaped fill under another/no native ID may be this
        # source order's real entry. A linked rejection must never hide it.
        return Outcome(
            "ambiguous", "Uncertain", "native_rejection_with_uncorrelated_fill",
            tuple(sorted(event.id for event in matched + uncorrelated_fills)), True,
        )
    if rejections:
        # Exact durable correlation was checked by evidence_matches. Multiple
        # distinct rejections are replays unless their reasons disagree.
        reasons = {normalize_native_reason(event.reason) for event in rejections}
        if len(reasons) > 1:
            return Outcome("ambiguous", "Uncertain", "native_rejection_reason_collision", ids, True)
        return Outcome("rejected", "Rejected", next(iter(reasons)) or "native_order_rejected", ids, True)
    deadline = _utc(intent.created_at) + timedelta(seconds=SETTLEMENT_SECONDS + CLOCK_SKEW_SECONDS)
    # #2113: tuple-shaped but unlinked native events are observable uncertainty
    # only once settlement has expired. Before that, the fill reconciler and the
    # executor's own pending loop own the order; writing Sent -> Uncertain while
    # a normal fill is still being linked mislabels healthy entries (observed
    # in prod once continuous intent contracts began resolving).
    if (uncorrelated_fills or uncorrelated_rejections) and _utc(now) < deadline:
        return Outcome("pending", None, None)
    if uncorrelated_fills or uncorrelated_rejections:
        if uncorrelated_fills and uncorrelated_rejections:
            reason = "native_events_missing_durable_correlation"
        elif uncorrelated_fills:
            reason = "native_fill_missing_durable_correlation"
        else:
            reason = "native_rejection_missing_durable_correlation"
        return Outcome(
            "uncertain", "Uncertain", reason,
            tuple(sorted(event.id for event in uncorrelated_fills + uncorrelated_rejections)), True,
        )

    if _utc(now) >= deadline:
        if fills:
            return Outcome("uncertain", "Uncertain", "partial_fill_unresolved", ids, True)
        return Outcome("uncertain", "Uncertain", "settlement_expired_without_native_finality", (), True)
    if fills:
        return Outcome("partial", "PartiallyFilled", "native_partial_fill", ids)
    return Outcome("pending", None, None)


def outcomes_for(intents: Iterable[Intent], evidence: Iterable[Evidence], *, now: datetime) -> dict[str, Outcome]:
    """Apply the collision guard before individual finality decisions."""
    intents = list(intents)
    evidence = list(evidence)
    collisions: dict[str, list[str]] = {intent.id: [] for intent in intents}
    for event in evidence:
        candidates = [intent for intent in intents if evidence_matches(intent, event)]
        if len(candidates) > 1:
            for intent in candidates:
                collisions[intent.id].append(event.id)
    result: dict[str, Outcome] = {}
    for intent in intents:
        if collisions[intent.id]:
            result[intent.id] = Outcome(
                "ambiguous", "Uncertain", "native_evidence_matches_multiple_source_orders",
                tuple(sorted(collisions[intent.id])), True,
            )
        else:
            result[intent.id] = finality_for_intent(intent, evidence, now=now)
    return result


# Queries intentionally select persisted evidence only.  No REST or broker lookup
# belongs in this worker.
def _intents_sql_params(now: datetime | None = None) -> tuple[int, int, int]:
    """(fresh, linked repair, unlinked repair) budgets.

    Each sub-lane is reserved half the repair budget. A budget of 1 cannot be
    split, so the single slot alternates between sub-lanes by minute parity;
    neither sub-lane is ever starved for more than one pass.
    """
    budget = UNCERTAIN_REPAIR_BATCH_SIZE
    if budget < 2:
        minute = int((now or datetime.now(timezone.utc)).timestamp() // 60)
        linked = budget if minute % 2 == 0 else 0
    else:
        linked = (budget + 1) // 2
    return FRESH_INTENT_BATCH_SIZE, linked, budget - linked


_INTENTS_SQL = """
WITH accepted_intents AS (
    SELECT ei.id::text, ei.live_order_id, ei.source_account, ei.canonical_contract,
           ei.requested_action, ei.requested_quantity, ei.created_at, lo.status,
           ei.finality_state, lo.decision_fingerprint, ei.native_order_id,
           (ls.is_enabled AND (ls.role = 'live' OR sa.role = 'copy_master')) AS enabled_alert_seat
      FROM execution_intents ei
      JOIN live_orders lo ON lo.id = ei.live_order_id
      JOIN live_strategies ls ON ls.id = lo.live_strategy_id
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE EXISTS (
           SELECT 1 FROM execution_transport_attempts eta
            WHERE eta.execution_intent_id = ei.id AND eta.transport_state = 'accepted'
     )
        -- #2069: the transport-attempt row is an unawaited shadow-ledger write
        -- (engine/src/live/execution_ledger.py) and can be lost. An intent
        -- with NO attempt row at all must still reach settlement finality, or
        -- its source order stays 'Sent' forever with no observable
        -- uncertainty. Intents whose attempts are all non-accepted (a recorded
        -- transport failure/timeout) are unchanged. Tuple-only native evidence
        -- is never terminal (_tuple_matches/has_durable_correlation), so such a
        -- row can only become Uncertain after settlement, never Filled/Rejected
        -- without an exact durable link.
        OR NOT EXISTS (
           SELECT 1 FROM execution_transport_attempts eta
            WHERE eta.execution_intent_id = ei.id
     )
), fresh AS (
    SELECT *, 0 AS repair_lane
      FROM accepted_intents
     WHERE status IN ('Sent', 'Pending', 'PartiallyFilled')
       AND finality_state IN ('pending', 'partial')
     ORDER BY created_at DESC, id DESC
     LIMIT %s
), repairable AS (
    -- #2113: the repair lane must not starve. Only live statuses that
    -- _persist_outcome can ever write (eligible + matching terminal) are
    -- admitted, so permanently unpersistable rows (e.g. Discarded) cannot pin
    -- the bounded batch.
    SELECT *, (NULLIF(BTRIM(native_order_id), '') IS NOT NULL) AS durably_linked,
           -- Stateless fair rotation: the reconciler runs about once a minute,
           -- so a per-minute hash re-orders each tier every pass and no fixed
           -- subset of non-terminalizing rows can monopolize the budget.
           md5(id || to_char(date_trunc('minute', NOW()), 'YYYYMMDDHH24MI')) AS rotation_key
      FROM accepted_intents
     WHERE (status = 'Uncertain' OR finality_state IN ('uncertain', 'ambiguous'))
       AND status IN ('Sent', 'Pending', 'PartiallyFilled', 'Uncertain', 'Filled', 'Rejected')
), repair_linked AS (
    -- Rows with a durable native_order_id can actually terminalize, so they
    -- get a reserved half of the repair budget...
    SELECT * FROM repairable WHERE durably_linked
     ORDER BY rotation_key, id
     LIMIT %s
), repair_unlinked AS (
    -- ...and unlinked rows (which may still terminalize by decision
    -- fingerprint) always keep the other half.
    SELECT * FROM repairable WHERE NOT durably_linked
     ORDER BY rotation_key, id
     LIMIT %s
), repair AS (
    SELECT id, live_order_id, source_account, canonical_contract, requested_action,
           requested_quantity, created_at, status, finality_state, decision_fingerprint,
           native_order_id, enabled_alert_seat, 1 AS repair_lane
      FROM repair_linked
    UNION ALL
    SELECT id, live_order_id, source_account, canonical_contract, requested_action,
           requested_quantity, created_at, status, finality_state, decision_fingerprint,
           native_order_id, enabled_alert_seat, 1 AS repair_lane
      FROM repair_unlinked
)
SELECT id, live_order_id, source_account, canonical_contract, requested_action,
       requested_quantity, created_at, status, decision_fingerprint, native_order_id,
       enabled_alert_seat
  FROM (
      -- repair_lane is deliberately projected by each UNION branch before it is
      -- used below. Keeping the lane inside this derived relation prevents an
      -- ORDER BY reference to a non-emitted UNION column (which PostgreSQL
      -- rejects) while retaining a deterministic fair-batch order.
      SELECT id, live_order_id, source_account, canonical_contract, requested_action,
             requested_quantity, created_at, status, decision_fingerprint, native_order_id,
             enabled_alert_seat, repair_lane
        FROM fresh
      UNION ALL
      SELECT id, live_order_id, source_account, canonical_contract, requested_action,
             requested_quantity, created_at, status, decision_fingerprint, native_order_id,
             enabled_alert_seat, repair_lane
        FROM repair
  ) AS selected_intents
 ORDER BY repair_lane ASC,
          CASE WHEN repair_lane = 0 THEN created_at END DESC,
          CASE WHEN repair_lane = 1 THEN created_at END ASC,
          id ASC
"""
# Per-intent, account/time-indexed candidate reads. The SQL intentionally admits
# one more row than the configured limit; callers return uncertainty if that row
# exists instead of treating a truncated population as sufficient finality proof.
_FILLS_SQL = """
SELECT execution_id::text AS id, account, instrument AS contract, side, quantity,
       nt_time AS occurred_at, NULL::text AS reason, NULL::text AS decision_fingerprint,
       NULLIF(order_id, '') AS native_order_id
  FROM nt_executions
 WHERE account = %s
   AND nt_time BETWEEN %s AND %s
 ORDER BY nt_time, id
 LIMIT %s
"""
_REJECTIONS_SQL = """
SELECT id::text, account, instrument AS contract, order_action AS side, quantity,
       nt_time AS occurred_at, native_reason AS reason, decision_fingerprint,
       NULLIF(order_id, '') AS native_order_id
  FROM nt_order_events
 WHERE account = %s
   AND order_state IN ('Rejected', 'Reject')
   AND nt_time BETWEEN %s AND %s
 ORDER BY nt_time, id
 LIMIT %s
"""


def _as_intent(row: dict[str, Any]) -> Intent:
    return Intent(
        id=row["id"], live_order_id=row["live_order_id"], account=row["source_account"],
        contract=row["canonical_contract"], action=row["requested_action"],
        quantity=row["requested_quantity"], created_at=row["created_at"], status=row["status"],
        decision_fingerprint=row.get("decision_fingerprint"), native_order_id=row.get("native_order_id"),
        enabled_alert_seat=bool(row.get("enabled_alert_seat")),
    )


_RESERVED_CONTRACTS_SQL = """
SELECT execution_intent_id::text AS intent_id,
       COUNT(*) AS reservations,
       COUNT(resolved_contract) AS resolved_count,
       COUNT(DISTINCT resolved_contract) AS distinct_contracts,
       MIN(resolved_contract) AS resolved_contract
  FROM execution_dispatch_reservations
 WHERE execution_intent_id = ANY(%s::uuid[])
 GROUP BY execution_intent_id
"""


def _attach_reserved_contracts(cur, intents: list[Intent]) -> list[Intent]:
    """#2134: attach the reservation's dated contract when it is unambiguous.

    Only an intent whose every reservation (one per dispatch attempt) recorded
    the SAME non-null resolved contract gets one; anything else keeps the
    read-time fallback. A missing table (pre-migration) is a no-op.
    """
    if not intents:
        return intents
    cur.execute("SELECT to_regclass('execution_dispatch_reservations') IS NOT NULL AS present", ())
    row = cur.fetchone()
    if not row or not row["present"]:
        return intents
    cur.execute(_RESERVED_CONTRACTS_SQL, ([intent.id for intent in intents],))
    reserved: dict[str, str] = {}
    for item in cur.fetchall():
        if (item["reservations"] == item["resolved_count"]
                and item["distinct_contracts"] == 1 and item["resolved_contract"]):
            reserved[item["intent_id"]] = item["resolved_contract"]
    return [replace(intent, reserved_contract=reserved.get(intent.id)) for intent in intents]


def _as_evidence(row: dict[str, Any], kind: str) -> Evidence:
    return Evidence(
        id=f"{kind}:{row['id']}", kind=kind, account=row["account"], contract=row["contract"],
        side=row["side"], quantity=row.get("quantity"), occurred_at=row["occurred_at"],
        reason=normalize_native_reason(row.get("reason")),
        decision_fingerprint=row.get("decision_fingerprint"), native_order_id=row.get("native_order_id"),
    )


def _candidate_window(intent: Intent) -> tuple[datetime, datetime]:
    span = timedelta(seconds=MATCH_WINDOW_SECONDS + CLOCK_SKEW_SECONDS)
    created_at = _utc(intent.created_at)
    return created_at - span, created_at + span


def _read_evidence_for_intent(cur, intent: Intent) -> tuple[list[Evidence], bool]:
    """Read a bounded native candidate set and report overflow explicitly."""
    start, end = _candidate_window(intent)
    rows: list[tuple[str, dict[str, Any]]] = []
    overflow = False
    for sql, kind in ((_FILLS_SQL, "fill"), (_REJECTIONS_SQL, "rejection")):
        cur.execute(sql, (intent.account, start, end, EVIDENCE_CANDIDATE_LIMIT + 1))
        candidate_rows = cur.fetchall()
        if len(candidate_rows) > EVIDENCE_CANDIDATE_LIMIT:
            overflow = True
            candidate_rows = candidate_rows[:EVIDENCE_CANDIDATE_LIMIT]
        rows.extend((kind, row) for row in candidate_rows)
    return ([_as_evidence(row, kind) for kind, row in rows], overflow)


def _persist_outcome(cur, intent: Intent, outcome: Outcome) -> bool:
    """Atomically apply one compatible local finality transition.

    Both source records are locked before any event receipt is appended. A stale
    executor cannot finalize an intent if its paired live order has moved to an
    incompatible terminal state; a matching already-terminal pair is idempotent.
    """
    if outcome.state == "pending" or outcome.status is None:
        return False
    cur.execute(
        """SELECT lo.status AS live_status, lo.filled_at, ei.finality_state
             FROM live_orders lo
             JOIN execution_intents ei ON ei.live_order_id = lo.id
            WHERE lo.id = %s AND ei.id = %s::uuid
            FOR UPDATE OF lo, ei""",
        (intent.live_order_id, intent.id),
    )
    current = cur.fetchone()
    if current is None:
        log.warning("finality_persist_refused: missing_or_mismatched_pair order_id=%s intent_id=%s", intent.live_order_id, intent.id)
        return False

    live_status = current["live_status"]
    finality_state = current["finality_state"]
    terminal_live = {"Filled", "Rejected"}
    terminal_finality = {"filled", "rejected"}
    # Terminal local facts are peers, not priorities: a competing terminal result
    # must be investigated, not overwritten by this reconciliation pass.
    if live_status in terminal_live and live_status != outcome.status:
        log.warning("finality_persist_refused: incompatible_live_status order_id=%s current=%s candidate=%s", intent.live_order_id, live_status, outcome.status)
        return False
    if finality_state in terminal_finality and finality_state != outcome.state:
        log.warning("finality_persist_refused: incompatible_intent_finality intent_id=%s current=%s candidate=%s", intent.id, finality_state, outcome.state)
        return False

    eligible_live = {"Sent", "Pending", "PartiallyFilled", "Uncertain"}
    if live_status != outcome.status and live_status not in eligible_live:
        log.warning("finality_persist_refused: ineligible_live_status order_id=%s current=%s", intent.live_order_id, live_status)
        return False

    # The pair must remain consistent even if a trigger, altered isolation
    # policy, or unexpected zero-row update rejects the second write. SQL errors
    # abort the enclosing transaction; this savepoint also rolls back the
    # otherwise non-error zero-row refusal after live_orders has changed.
    cur.execute("SAVEPOINT finality_outcome", ())

    if live_status != outcome.status:
        cur.execute(
            """UPDATE live_orders
                   SET status = %s,
                       error_message = CASE WHEN %s IS NULL THEN error_message ELSE %s END,
                       filled_at = CASE WHEN %s = 'Filled'
                                      THEN COALESCE(filled_at, %s::timestamptz)
                                      ELSE filled_at END
                 WHERE id = %s AND status = %s
             RETURNING id""",
            (outcome.status, outcome.reason, outcome.reason, outcome.status,
             outcome.filled_at, intent.live_order_id, live_status),
        )
        if cur.fetchone() is None:
            # This should be unreachable while locked, but is a fail-closed guard
            # against altered isolation/trigger behavior.
            cur.execute("ROLLBACK TO SAVEPOINT finality_outcome", ())
            cur.execute("RELEASE SAVEPOINT finality_outcome", ())
            log.warning("finality_persist_refused: live_update_not_applied order_id=%s", intent.live_order_id)
            return False

    if finality_state != outcome.state:
        cur.execute(
            """UPDATE execution_intents
                   SET finality_state = %s, finality_reason = %s,
                       finalized_at = CASE WHEN %s IN ('filled', 'rejected') THEN NOW() ELSE finalized_at END
                 WHERE id = %s::uuid AND finality_state = %s
             RETURNING id""",
            (outcome.state, outcome.reason, outcome.state, intent.id, finality_state),
        )
        if cur.fetchone() is None:
            cur.execute("ROLLBACK TO SAVEPOINT finality_outcome", ())
            cur.execute("RELEASE SAVEPOINT finality_outcome", ())
            log.warning("finality_persist_refused: intent_update_not_applied intent_id=%s", intent.id)
            return False

    fingerprint = evidence_fingerprint(intent, outcome)
    cur.execute(
        """INSERT INTO execution_finality_events
               (execution_intent_id, finality_state, native_reason, evidence_ids, evidence_fingerprint)
           VALUES (%s::uuid, %s, %s, %s::jsonb, %s)
           ON CONFLICT (execution_intent_id, evidence_fingerprint) DO NOTHING
           RETURNING id""",
        (intent.id, outcome.state, outcome.reason, json.dumps(outcome.evidence_ids), fingerprint),
    )
    inserted = cur.fetchone() is not None
    cur.execute("RELEASE SAVEPOINT finality_outcome", ())
    return inserted


def _purge(cur) -> None:
    """Delete one deterministic, retention-expired batch without audit-table UPDATE.

    A DELETE acquires its own row locks. Concurrent passes may select an overlapping
    bounded candidate batch, but a row deleted by the other pass is skipped
    idempotently; neither pass can delete a non-expired row. Do not add
    ``FOR UPDATE`` here: PostgreSQL requires UPDATE privilege for it, while this
    append-only audit table intentionally grants the runtime role only SELECT,
    INSERT, and DELETE.
    """
    cur.execute(
        """WITH expired AS (
               SELECT id
                 FROM execution_finality_events
                WHERE created_at < NOW() - make_interval(days => %s)
                ORDER BY id
                LIMIT %s
           )
           DELETE FROM execution_finality_events AS event
            USING expired
            WHERE event.id = expired.id
              -- Recheck retention on the target row before deleting it.
              AND event.created_at < NOW() - make_interval(days => %s)""",
        (RETENTION_DAYS, PURGE_BATCH_SIZE, RETENTION_DAYS),
    )


def _notify(outcome: Outcome, intent: Intent) -> None:
    """Use Ralph's notification chokepoint; notifications have no trading side effect."""
    if not (outcome.alert and intent.enabled_alert_seat):
        return
    try:
        notify(
            "nt_entry_finality",
            str(intent.live_order_id),
            "WARNING",
            "⚠️ <b>Ralph NT Entry Finality</b>\n\n"
            f"Order: {intent.live_order_id}\nState: {outcome.state}\nReason: {outcome.reason or 'native evidence'}",
            source="services/nt-webhook/finality.py", parse_mode="HTML", timeout=10,
        )
    except Exception:
        log.exception("finality_alert_failed: order_id=%s", intent.live_order_id)


def reconcile_entry_finality(now: datetime | None = None) -> dict[str, int]:
    """Run one bounded reconciliation pass and return local accounting stats."""
    now = _utc(now or datetime.now(timezone.utc))
    stats = {"examined": 0, "filled": 0, "rejected": 0, "uncertain": 0, "ambiguous": 0, "partial": 0}
    alerts: list[tuple[Outcome, Intent]] = []
    with psycopg2.connect(DB_DSN) as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(_INTENTS_SQL, _intents_sql_params())
            intents = _attach_reserved_contracts(cur, [_as_intent(row) for row in cur.fetchall()])
            evidence_by_id: dict[str, Evidence] = {}
            overflowed: set[str] = set()
            for intent in intents:
                candidates, overflow = _read_evidence_for_intent(cur, intent)
                if overflow:
                    overflowed.add(intent.id)
                for candidate in candidates:
                    evidence_by_id[candidate.id] = candidate
            for intent in intents:
                stats["examined"] += 1
            computed = outcomes_for(intents, evidence_by_id.values(), now=now)
            for intent in intents:
                outcome = computed[intent.id]
                if intent.id in overflowed:
                    outcome = Outcome(
                        "uncertain", "Uncertain", "native_evidence_candidate_limit_exceeded",
                        outcome.evidence_ids, True,
                    )
                if _persist_outcome(cur, intent, outcome):
                    stats[outcome.state] = stats.get(outcome.state, 0) + 1
                    if outcome.alert:
                        alerts.append((outcome, intent))
            _purge(cur)
        conn.commit()
    for outcome, intent in alerts:
        _notify(outcome, intent)
    log.info("entry_finality_done: %s", stats)
    return stats


if __name__ == "__main__":
    reconcile_entry_finality()
