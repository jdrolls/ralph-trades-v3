#!/usr/bin/env python3
"""Capture fee-independent, source-backed evaluation research for review.

Attended read-only capture: no publications, winners, accounts or orders are
written. Historical edge state is copied into the artifact for audit, while
technical inventory and corrected replay determine whether a row is captured.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'engine'), str(ROOT / 'scripts')]

from sqlalchemy import text
from evaluation_publisher import (CandidateExclusion, classify_inventory,
    inventory_query, source_revision, _jsonable, load_replay_checkpoint,
    save_replay_checkpoint)
from src.core.apex import _equity_paths_for_simulation, _transaction_costs_for_eval
from src.core.apex_evaluation_product import purchased_apex_50k_contracts, EVALUATION_RULE_VERSION
from src.core.evaluation_quality import evaluate_quality
from src.core.firm_configs import score_winner_all_firms_batched
from src.core.pa_lifecycle import TradePath
from src.database.connection import get_db
from src.utils.trading_calendar import trading_session_ordinals, get_trading_days


def digest(value):
    return hashlib.sha256(json.dumps(_jsonable(value), sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def discovery_inventory_query():
    # Retain the canonical mode-filtered inventory and add discovery-time identity.
    query = inventory_query()
    if 'w.strategy_type_id, w.instrument_id, w.parameters,' not in query or 'r.parameters AS run_parameters' not in query:
        raise ValueError('canonical inventory no longer exposes required discovery identity')
    return query.replace(
        'w.strategy_type_id, w.instrument_id, w.parameters,',
        'w.name AS winner_name, w.created_at AS discovered_at, '
        'r.run_timestamp, r.backtest_end, '
        'w.strategy_type_id, w.instrument_id, w.parameters,',
    )


def replay_candidate(winner):
    import pandas as pd
    from discovery_timed_paths import build_timed_paths
    try:
        sizing = float(winner['parameters'].get('contract_size', 1))
        config, _ = purchased_apex_50k_contracts(sizing, platform='tradovate')
    except (ValueError, TypeError) as exc:
        raise CandidateExclusion('incompatible_contract_size', str(exc)) from exc
    result = score_winner_all_firms_batched(winner['winner_id'], [('apex', 50000)],
        (winner['strategy_type_id'], winner['instrument_id'], winner['parameters'],
         winner.get('apex_potential_score', 0), winner['winner_mode']), backtest_only=True)
    replay = result.get('__backtest__')
    if not replay:
        meta = result.get('__meta__') or {}
        if meta.get('trade_count') == 0:
            raise CandidateExclusion('no_backtest_trades')
        pair = result.get(('apex', 50000))
        pair_error = pair.get('error') if isinstance(pair, dict) else None
        if isinstance(pair_error, str) and pair_error.startswith('No instrument config'):
            raise CandidateExclusion('unsupported_instrument', pair_error)
        if isinstance(pair_error, str) and ('Unknown strategy' in pair_error or 'Strategy not found' in pair_error):
            raise CandidateExclusion('unsupported_strategy', pair_error)
        raise RuntimeError(f"corrected backtest failed for winner {winner['winner_id']}: {pair_error or 'missing __backtest__'}")
    if float(replay['strategy_contracts']) != sizing:
        raise CandidateExclusion('sizing_mismatch')
    frame = replay['trades'].copy()
    frame['CloseTime'] = pd.to_datetime(frame['CloseTime'], utc=True)
    frame = frame.sort_values('CloseTime', kind='stable')
    costs = _transaction_costs_for_eval(frame)
    values, offsets, verified = _equity_paths_for_simulation(frame, replay['equity_path_contract'])
    if costs is None or not verified:
        raise CandidateExclusion('missing_verified_equity_paths')
    days = trading_session_ordinals(frame['CloseTime'], config.session_calendar_id)
    entry_days = trading_session_ordinals(pd.to_datetime(frame['EntryTime'], utc=True), config.session_calendar_id)
    if replay.get('market_bar_index') is None:
        raise CandidateExclusion('missing_market_bar_clock')
    paths = build_timed_paths(frame, replay['market_bar_index'], config.session_calendar_id,
                              values, offsets, costs)
    cutoff = pd.to_datetime(replay['data_end_timestamp'], utc=True)
    # A bar timestamp does not prove that its session has finished. Use only
    # preceding sessions for fully observed deadline denominators.
    cutoff_session = int(trading_session_ordinals(pd.DatetimeIndex([cutoff]), config.session_calendar_id)[0])
    end_day = cutoff_session - 1
    first_day = int(trading_session_ordinals(pd.DatetimeIndex([
        pd.to_datetime(replay['dataset_provenance']['start'], utc=True)]), config.session_calendar_id)[0])
    # Start the research clock on market sessions, including sessions with no trades.
    decisions = [day.toordinal() for day in get_trading_days(
        date.fromordinal(max(first_day, end_day - 364)), date.fromordinal(end_day))]
    observed = replay.get('market_session_days', {}).get(config.session_calendar_id)
    if not isinstance(observed, list):
        raise CandidateExclusion('missing_market_sessions')
    missing = sorted(set(decisions) - set(observed))
    if missing:
        raise CandidateExclusion('missing_market_sessions')
    quality = asdict(evaluate_quality(paths, decisions, config, data_end_day=end_day))
    post_discovery = {'status': 'unavailable', 'reason': 'missing_candidate_availability_or_parameter_identity'}
    if (winner.get('discovered_at') and winner.get('backtest_end')
            and winner.get('run_parameters') == winner.get('parameters')):
        known = max(pd.to_datetime(winner['discovered_at'], utc=True),
                    pd.to_datetime(winner['backtest_end'], utc=True))
        # Begin on the next session so a partially observed discovery day cannot
        # contribute trades that happened before this strategy existed.
        known_day = int(trading_session_ordinals(pd.DatetimeIndex([known]), config.session_calendar_id)[0])
        forward_decisions = [day for day in decisions if day > known_day]
        if forward_decisions:
            post_discovery = {'status': 'measured',
                'scope': 'post_discovery_corrected_replay_not_live_forward_test',
                'known_at': known.isoformat(),
                'quality': asdict(evaluate_quality(paths, forward_decisions, config, data_end_day=end_day))}
        else:
            post_discovery = {'status': 'insufficient', 'reason': 'no_fully_observed_session_since_discovery'}
    recent = [path for path in paths if end_day - 29 <= path.session_day <= end_day
              and path.entry_session_day >= end_day - 29 and path.closed]
    net = sum(path.terminal_profit for path in recent)
    balance = peak = drawdown = 0.0
    for path in recent:
        for point in path.path_points:
            peak = max(peak, balance + point)
            drawdown = max(drawdown, peak - balance - point)
        balance += path.terminal_profit
    return _jsonable({
        'winner_id': winner['winner_id'], 'run_id': winner['run_id'],
        'winner_name': winner.get('winner_name'),
        # Preserve old selection state for audit. It never admits or excludes
        # the candidate from this current-model replay.
        'legacy_selection': {
            'status': winner.get('status'),
            'edge_status': winner.get('edge_status'),
            'edge_validated_at': winner.get('edge_validated_at'),
            'edge_gate_version': winner.get('edge_gate_version'),
            'edge_fill_model': winner.get('edge_fill_model'),
            'edge_oos_start': winner.get('edge_oos_start'),
            'edge_oos_end': winner.get('edge_oos_end'),
            'assignment_eligible': winner.get('assignment_eligible'),
            'assignment_ineligible_reason': winner.get('assignment_ineligible_reason'),
            'sl_floor_status': winner.get('sl_floor_status'),
        },
        'candidate_availability': {'discovered_at': winner.get('discovered_at'),
            'run_timestamp': winner.get('run_timestamp'),
            'training_end': winner.get('backtest_end'),
            'current_edge_validated_at': winner.get('edge_validated_at')},
        'evaluation_sample': 'retrospective_sliding_starts_not_forward_validation',
        'start_policy': 'fresh_account_waits_for_next_new_strategy_trade; never_inherits_open_position',
        'strategy_type': winner['strategy_type_id'], 'instrument': winner['instrument_id'],
        'parameters': replay['parameters'], 'parameter_hash': digest(replay['parameters']),
        'sizing': sizing, 'session': 'GLOBEX', 'rule_version': EVALUATION_RULE_VERSION,
        'data_start': replay['dataset_provenance']['start'], 'data_end': cutoff,
        'fully_observed_through_day': end_day,
        'market_session_coverage': {'status': 'no_missing_session_dates',
            'expected_session_count': len(decisions), 'missing_session_days': missing,
            'limitation': 'Session-date coverage does not certify every intraday minute.'},
        'source': replay['dataset_provenance'],
        'execution_contract': replay['backtest_execution_contract'],
        'quality': quality, 'post_discovery': post_discovery,
        'recent': {'window_calendar_days': 30, 'start_day': end_day - 29,
            'scope': 'completed_trades_entered_and_exited_inside_window',
            'end_day': end_day, 'net_profit': net, 'trades': len(recent),
            'max_drawdown': drawdown, 'status': 'insufficient' if len(recent) < 10
                else 'observed_positive' if net > 0 else 'observed_nonpositive'},
        'historical_run_provenance_available': bool(winner.get('dataset_hash') and winner.get('provenance')),
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--checkpoint', help='Local replay checkpoint (defaults to <output>.checkpoint.json)')
    args = parser.parse_args()
    revision = source_revision()
    with get_db() as db:
        db.execute(text('SET TRANSACTION READ ONLY'))
        inventory = [dict(row._mapping) for row in db.execute(text(discovery_inventory_query()))]
    eligible, excluded = classify_inventory(inventory)
    inventory_hash = digest(inventory)
    report = {'contract_version': 'discovery-capture/v1', 'source_revision': revision,
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'inventory_count': len(inventory), 'inventory_hash': inventory_hash,
        'initial_eligible_count': len(eligible), 'excluded': excluded, 'candidates': [],
        'policy_validation_status': 'not_evaluated',
        'sampling': {'horizon_calendar_days': 30, 'window_calendar_days': 365,
            'starts': 'market_session_decisions_including_no_trade_sessions',
            'cash_horizon_required': False, 'execution_certificate_required': False}}
    checkpoint_path = Path(args.checkpoint) if args.checkpoint else Path(f'{args.output}.checkpoint.json')
    checkpoint = load_replay_checkpoint(
        checkpoint_path, source_revision=revision,
        inventory_manifest_hash=inventory_hash, inventory_count=len(inventory),
        replay_context_hash='discovery-capture-v1',
    )
    completed = dict(checkpoint.get('completed', {}))
    for index, winner in enumerate(eligible):
        print(json.dumps({'progress': index+1, 'eligible': len(eligible)}), flush=True)
        prior = completed.get(str(winner['winner_id']))
        if isinstance(prior, dict) and prior.get('status') == 'replayed' and isinstance(prior.get('value'), dict):
            report['candidates'].append(prior['value'])
            continue
        if isinstance(prior, dict) and prior.get('status') == 'excluded':
            report['excluded'].append({'winner_id': winner['winner_id'], 'reasons': prior.get('reasons', []), 'detail': prior.get('detail', '')})
            continue
        try:
            value = replay_candidate(winner)
            report['candidates'].append(value)
            completed[str(winner['winner_id'])] = {'status': 'replayed', 'value': value}
        except CandidateExclusion as exc:
            report['excluded'].append({'winner_id': winner['winner_id'], 'reasons': [exc.reason]})
            completed[str(winner['winner_id'])] = {'status': 'excluded', 'reasons': [exc.reason], 'detail': str(exc)}
        if (index + 1) % 25 == 0:
            save_replay_checkpoint(
                checkpoint_path, source_revision=revision,
                inventory_manifest_hash=inventory_hash, inventory_count=len(inventory),
                replay_context_hash='discovery-capture-v1',
                completed=completed,
            )
    save_replay_checkpoint(
        checkpoint_path, source_revision=revision,
        inventory_manifest_hash=inventory_hash, inventory_count=len(inventory),
        replay_context_hash='discovery-capture-v1', completed=completed,
    )
    if len(report['candidates']) + len(report['excluded']) != len(inventory):
        raise RuntimeError('inventory reconciliation failed')
    report['artifact_hash'] = digest(report)
    output = Path(args.output)
    temporary = output.with_suffix(output.suffix + '.tmp')
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + '\n')
    temporary.replace(output)
    print(json.dumps({'output': str(output), 'candidates': len(report['candidates']),
        'excluded': len(report['excluded']), 'published': False}))


if __name__ == '__main__':
    main()
