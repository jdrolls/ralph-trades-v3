#!/usr/bin/env python3
"""Produce canary sessions from the existing complete post-market audit.

No standalone JSON-input/write CLI: production observations are derived from
DB rows and the audit's own verdict, never operator-supplied fill counts.
The first instrumented feature is canary_selfcheck. Other changed paths need
an explicit exercised-signal producer before they can earn SLO evidence.
"""
from __future__ import annotations

from datetime import datetime, time, timezone
from decimal import Decimal, InvalidOperation
import re
import math
from zoneinfo import ZoneInfo

from sqlalchemy import text
from canary_rollout_common import (
    content_hash, executor_event_receipt, insert_executor_event, json_value,
)
from execution_fidelity_evidence import build_archetype_key, _catalog


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime):
        raise ValueError('missing timestamp')
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def positive_int(value):
    return type(value) is int and value > 0


def contract_scale(value):
    try:
        scale = Decimal(str(value))
        if not scale.is_finite() or scale <= 0:
            raise ValueError('invalid_contract_scale')
        return scale
    except InvalidOperation as exc:
        raise ValueError('invalid_contract_scale') from exc


def build_observation(*, feature, seat, strategy, signals, orders, fills,
                      audit, session_date, now):
    """Validate authoritative input; any gap raises rather than yielding green."""
    start = datetime.combine(session_date, time.min, ZoneInfo('America/Denver')).astimezone(timezone.utc)
    end = datetime.combine(session_date, time(17), ZoneInfo('America/New_York')).astimezone(timezone.utc)
    if session_date.weekday() >= 5 or utc(now) < end:
        raise ValueError('session_not_complete')
    if feature['phase'] != 'canary' or utc(feature['updated_at']) > start:
        raise ValueError('canary_not_active_for_complete_session')
    commit = feature['target_commit']
    if not isinstance(commit, str) or not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('target_commit_not_exact')
    if (seat['role'] not in {'bench', 'test'} or seat['executor_revision'] != 'canary'
            or not re.fullmatch(r'SimRalph-[1-9][0-9]*', seat['account'] or '')):
        raise ValueError('unsafe_canary_seat')
    if audit.get('complete') is not True or audit.get('category') != 'A_MATCH':
        raise ValueError('audit_not_complete_exact_match')
    if not audit.get('run_id') or not audit.get('source_commit'):
        raise ValueError('audit_provenance_missing')
    if not orders:
        raise ValueError('no_real_orders')
    by_fingerprint = {}
    for event in signals:
        detail = event['detail']
        if (event['feature_name'] != feature['feature_name'] or event['phase'] != 'canary'
                or event['executor_revision'] != 'canary' or event['live_strategy_id'] != seat['id']
                or detail.get('schema_version') != 'executor-canary-signal/v1'
                or detail.get('action') != 'canary_signal_exercised'
                or detail.get('feature_name') != feature['feature_name']):
            raise ValueError('invalid_exercise_receipt')
        body = {k: event[k] for k in ('feature_name', 'phase', 'live_strategy_id', 'executor_revision', 'detail')}
        if content_hash(body) != event['event_hash']:
            raise ValueError('exercise_receipt_hash_mismatch')
        if (detail.get('target_commit') != commit or detail.get('account') != seat['account']
                or detail.get('winner_id') != str(strategy['winner_id'])
                or detail.get('instrument_id') != strategy['instrument_id']
                or detail.get('strategy_type_id') != strategy['strategy_type_id']
                or contract_scale(detail.get('contract_size')) != contract_scale(strategy['contract_size'])
                or detail.get('strategy_snapshot', {}).get('parameters') != strategy['parameters']
                or detail.get('role') != seat['role'] or not positive_int(detail.get('process_id'))):
            raise ValueError('exercise_identity_or_version_mismatch')
        if not start <= utc(event['created_at']) < end:
            raise ValueError('exercise_outside_session')
        fp = detail.get('decision_fingerprint')
        if not isinstance(fp, str) or not re.fullmatch('[0-9a-f]{64}', fp) or fp in by_fingerprint:
            raise ValueError('ambiguous_decision_fingerprint')
        if not detail.get('source_bars') or not detail.get('source_window', {}).get('fingerprint') or not detail.get('strategy_snapshot', {}).get('fingerprint'):
            raise ValueError('signal_input_provenance_missing')
        by_fingerprint[fp] = event
    expected = matched = 0
    seen_orders, seen_native, seen_physical = set(), set(), set()
    used_events = []
    for order in orders:
        if order['id'] in seen_orders:
            raise ValueError('duplicate_order')
        seen_orders.add(order['id'])
        event = by_fingerprint.get(order['decision_fingerprint'])
        if event is None:
            raise ValueError('order_missing_exercised_signal')
        detail = event['detail']
        if (order['live_strategy_id'] != seat['id'] or order['effective_account'] != seat['account']
                or order['status'] != 'Filled' or order['action'] != detail['candidate']['action']
                or not start <= utc(order['created_at']) < end
                or not positive_int(order['quantity'])):
            raise ValueError('order_incomplete_or_misattributed')
        native = [row for row in fills if row['matched_order_id'] == order['id']]
        quantity = 0
        for row in native:
            native_id = row.get('execution_id')
            identity = (row['account'], native_id)
            physical = (row['account'], row['instrument'], row['side'],
                        Decimal(str(row['price'])), row['quantity'], utc(row['nt_time']))
            if not native_id or identity in seen_native or physical in seen_physical:
                raise ValueError('missing_or_duplicate_exported_fill_identity')
            seen_native.add(identity)
            seen_physical.add(physical)
            if (row['account'] != seat['account'] or row['instrument'] != order['contract_symbol']
                    or row['classification'] not in {'matched_order', 'partial_fill'}
                    or row['reconciled_at'] is None or not row.get('order_id')
                    or not math.isfinite(float(row['price']))
                    or row['side'] not in ({'Buy', 'Long'} if order['action'] == 'Buy' else {'Sell', 'Short'})
                    or not start <= utc(row['nt_time']) < end or not positive_int(row['quantity'])):
                raise ValueError('native_fill_not_real_reconciled_entry')
            quantity += row['quantity']
        if quantity != order['quantity']:
            raise ValueError('native_fill_coverage_incomplete')
        expected += order['quantity']
        matched += quantity
        used_events.append(event)
    key = build_archetype_key(strategy)
    detail = {
        'schema_version': 'executor-canary-session/v1', 'action': 'canary_session_observation',
        'target_commit': commit, 'session_date': session_date.isoformat(),
        'canary_started_at': utc(feature['updated_at']).isoformat(),
        'detector_layer': 'DB/fidelity', 'feature_exercised': True,
        'expected_fills': expected, 'matched_real_fills': matched,
        'fill_unit': 'entry_contracts', 'synthetic_fill_count': 0,
        'native_identity_source': 'exporter_execution_id_and_physical_fill_tuple',
        'new_fidelity_categories': [], 'classification': 'matched_order', 'evidence_kind': 'real_canary',
        'archetype_key': key, 'execution_fingerprint': _catalog.execution_fingerprint(key),
        'identity': {'seat_id': seat['id'], 'winner_id': str(strategy['winner_id']), 'account': seat['account']},
        'audit': audit,
        # Preserve actual source evidence after bounded signal-row retention expires.
        'source_signals': used_events, 'source_orders': orders, 'source_native_fills': fills,
    }
    return executor_event_receipt(feature_name=feature['feature_name'], phase='canary',
        live_strategy_id=seat['id'], executor_revision='canary', detail=json_value(detail))


# Prod nt_executions.side is Long/Short; Buy/Sell mirror build_observation's accepted set.
NT_SIDE_SIGN = {'Long': 1, 'Buy': 1, 'Short': -1, 'Sell': -1}


def seat_covered_by_export(db, seat, params, orders, coverage):
    """#2105: the NT export must reach ALL seat activity in the window, and the seat
    must be flat by then. Account fills are read regardless of order linkage or
    classification (bracket exits carry no ``matched_order_id``). Flatness is
    NT-native: a DB ``closed_at`` without an NT exit is not proof."""
    account_fills = db.execute(text("""
        SELECT nt_time, instrument, side, quantity FROM nt_executions
        WHERE account = :account AND nt_time >= :start AND nt_time < :end
    """), {**params, 'account': seat['account']}).mappings().all()
    events = db.execute(text("""
        SELECT created_at FROM executor_canary_events
        WHERE live_strategy_id = :sid AND created_at >= :start AND created_at < :end
          AND detail->>'action' IS DISTINCT FROM 'canary_session_observation'
    """), params).mappings().all()
    positions = db.execute(text("""
        SELECT opened_at, closed_at FROM live_positions
        WHERE live_strategy_id = :sid AND opened_at < :end
          AND (closed_at IS NULL OR closed_at >= :start)
    """), params).mappings().all()
    if any(row['closed_at'] is None for row in positions):
        return False  # still open: not flat at export time
    net = {}  # per contract: opposite fills in different instruments never cancel
    for row in account_fills:
        sign = NT_SIDE_SIGN.get(row['side'])
        if sign is None or not positive_int(row['quantity']) or not row['instrument']:
            return False  # unknown side / quantity / instrument: flatness unprovable
        net[row['instrument']] = net.get(row['instrument'], 0) + sign * row['quantity']
    if any(net.values()):
        return False  # NT shows an unexited entry, whatever the DB says
    stamps = ([row['created_at'] for row in orders] + [row['nt_time'] for row in account_fills]
              + [row['created_at'] for row in events]
              + [row[key] for row in positions for key in ('opened_at', 'closed_at')])
    return all(utc(stamp) <= coverage for stamp in stamps)


def emit_observations(db, *, target_date, categories, strategies, audit_complete, audit_run_id,
                      audit_source_commit, strategy_context=lambda value: value, now=None,
                      nt_coverage_max_ts=None):
    """Append only verified sessions; report each refused seat to the audit log.

    #2105: the NT export (16:05 ET) never covers the whole session, so coverage
    is judged per seat (``seat_covered_by_export``). Later activity is unverified.
    """
    now = now or datetime.now(timezone.utc)
    start = datetime.combine(target_date, time.min, ZoneInfo('America/Denver')).astimezone(timezone.utc)
    end = datetime.combine(target_date, time(17), ZoneInfo('America/New_York')).astimezone(timezone.utc)
    features = db.execute(text("""
        SELECT feature_name, phase, target_commit, updated_at FROM executor_feature_flags
        WHERE phase = 'canary'
    """)).mappings().all()
    if not features:
        return {'inserted': 0, 'blocked': []}
    seats = db.execute(text("""
        SELECT ls.id, ls.role, ls.executor_revision, sa.broker_account_name AS account
        FROM live_strategies ls JOIN sim_accounts sa ON sa.id = ls.sim_account_id
        WHERE ls.executor_revision = 'canary' FOR SHARE OF ls, sa
    """)).mappings().all()
    inserted, blocked = 0, []
    for seat in seats:
        sid = seat['id']
        params = {'sid': sid, 'start': start, 'end': end}
        orders = [dict(row) for row in db.execute(text("""
            SELECT id, live_strategy_id, effective_account, contract_symbol, action, quantity,
                   status, decision_fingerprint, created_at
            FROM live_orders WHERE live_strategy_id = :sid
              AND created_at >= :start AND created_at < :end ORDER BY id
        """), params).mappings()]
        fills = [dict(row) for row in db.execute(text("""
            SELECT ne.id, ne.execution_id, ne.order_id, ne.account, ne.price,
                   ne.instrument, ne.side, ne.quantity, ne.nt_time, ne.classification,
                   ne.reconciled_at, ne.matched_order_id
            FROM nt_executions ne JOIN live_orders lo ON lo.id = ne.matched_order_id
            WHERE lo.live_strategy_id = :sid AND lo.created_at >= :start AND lo.created_at < :end
            ORDER BY ne.id
        """), params).mappings()]
        try:
            seat_complete = (audit_complete is True and nt_coverage_max_ts is not None
                             and seat_covered_by_export(db, seat, params, orders, utc(nt_coverage_max_ts)))
        except (KeyError, TypeError, ValueError):
            seat_complete = False  # unprovable coverage fails safe to a blocked seat
        verdicts = [cat for cat, rows in categories.items() for row in rows if row['id'] == sid]
        for feature in features:
            events = [dict(row) for row in db.execute(text("""
                SELECT event_hash, feature_name, phase, live_strategy_id, executor_revision, detail, created_at
                FROM executor_canary_events WHERE live_strategy_id = :sid AND feature_name = :feature
                  AND created_at >= :start AND created_at < :end
                  AND detail->>'action' = 'canary_signal_exercised' ORDER BY id
            """), {**params, 'feature': feature['feature_name']}).mappings()]
            # SERIALIZABLE caller plus this predicate read ensures concurrent
            # conflicting collectors cannot both establish a first observation.
            existing = db.execute(text("""
                SELECT event_hash, detail FROM executor_canary_events
                WHERE feature_name = :feature AND live_strategy_id = :sid
                  AND detail->>'action' = 'canary_session_observation'
                  AND detail->>'target_commit' = :commit AND detail->>'session_date' = :day
            """), {'feature': feature['feature_name'], 'sid': sid,
                   'commit': feature['target_commit'], 'day': target_date.isoformat()}).mappings().all()
            try:
                receipt = build_observation(feature=dict(feature), seat=dict(seat), strategy=strategy_context(strategies[sid]),
                    signals=events, orders=orders, fills=fills, session_date=target_date, now=now,
                    audit={'complete': seat_complete, 'category': verdicts[0] if len(verdicts) == 1 else None,
                           'run_id': audit_run_id, 'source_commit': audit_source_commit})
                # Audit run identity changes on retries; physical source evidence
                # must not. Preserve the first receipt and never add its fills twice.
                intrinsic = lambda detail: {k: v for k, v in json_value(detail).items() if k != 'audit'}
                if existing and (len(existing) != 1 or intrinsic(existing[0]['detail']) != intrinsic(receipt['detail'])):
                    raise ValueError('canary_session_evidence_changed')
            except (KeyError, TypeError, ValueError) as exc:
                blocked.append({'seat_id': sid, 'reason': str(exc)})
                if existing:
                    # An old green cannot survive later contradictory/degraded
                    # evidence. The unchanged verifier treats this explicit invalid
                    # observation as inconclusive for this version's rollout.
                    invalidation = executor_event_receipt(
                        feature_name=feature['feature_name'], phase='canary', live_strategy_id=sid,
                        executor_revision='canary', detail={
                            'schema_version': 'executor-canary-session/v1',
                            'action': 'canary_session_observation', 'target_commit': feature['target_commit'],
                            'session_date': target_date.isoformat(), 'invalidation_reason': str(exc),
                        })
                    insert_executor_event(db, invalidation)
                continue
            if not existing:
                _, added = insert_executor_event(db, receipt)
                inserted += int(added)
    return {'inserted': inserted, 'blocked': blocked}
