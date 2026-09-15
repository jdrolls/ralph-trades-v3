#!/usr/bin/env python3
"""Attended historical comparison with separate feature and outcome replays.

April calibration uses the retained April snapshot. July features use only
files whose retained filesystem change times precede the July decision. Later
market data is admitted only to outcome replay. No database writes occur.
"""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from datetime import date, timedelta
import hashlib
import json
import re
import multiprocessing
from collections import OrderedDict
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'engine'), str(ROOT / 'scripts')]
import pandas as pd
from src.backtest.execution_profile import build_instrument_backtest_config
from src.backtest.vectorized import VectorizedBacktester
from src.core.apex import ApexPhaseSimulator, _equity_paths_for_simulation, _transaction_costs_for_eval
from src.core.apex_evaluation_product import purchased_apex_50k_contracts, EVALUATION_RULE_VERSION
from src.core.evaluation_quality import evaluate_quality
from src.core.firm_configs import scale_trades_for_contract_size
from src.core.pa_lifecycle import TradePath
from src.core.performance_evidence import proxy_score
from src.strategies import get_strategy
from src.data.loader import resample_to_timeframe
from src.backtest.signal_align import align_signals_to_1m
from src.utils.trading_calendar import get_trading_days, trading_session_ordinals
from discovery_policy_comparison import compare
from discovery_legacy_cash import prior_legacy_cash_baseline
from discovery_timed_paths import build_timed_paths

HISTORICAL_REVISION = 'b7c2c553188810d4d8431389a450cbb4c5e78594'
CALIBRATION_DAY = date(2026, 4, 20)
HOLDOUT_DAY = date(2026, 7, 1)
STABLE_STRATEGIES = {'bb_fade', 'bb_squeeze', 'donchian', 'grid_scalp', 'keltner', 'trend_mtf',
    'micro_scalp', 'mr', 'orb', 'rsi_bounce', 'stoch_pop', 'trend', 'va', 'vwap_bands'}

_WORKER_FRAMES = None
_SESSION_SET_CACHE = OrderedDict()
_SESSION_SET_CACHE_MAX = 128


def _cached_session_set(index, calendar_id):
    """Return session ordinals without retaining the source index/array.

    Historical replay calls this for the same immutable frame repeatedly.  The
    key hashes the complete normalized UTC index, so equal endpoints with a
    different interior (or DST representation) cannot collide.  Only the
    small immutable ordinal set is retained, with a bounded LRU.
    """
    normalized = pd.DatetimeIndex(index)
    if normalized.tz is None:
        normalized = normalized.tz_localize('UTC')
    else:
        normalized = normalized.tz_convert('UTC')
    normalized = normalized.as_unit('ns')
    key = (calendar_id, len(normalized), hashlib.sha256(normalized.asi8.tobytes()).digest())
    cached = _SESSION_SET_CACHE.get(key)
    if cached is not None:
        _SESSION_SET_CACHE.move_to_end(key)
        return cached
    result = frozenset(int(value) for value in trading_session_ordinals(normalized, calendar_id))
    _SESSION_SET_CACHE[key] = result
    _SESSION_SET_CACHE.move_to_end(key)
    while len(_SESSION_SET_CACHE) > _SESSION_SET_CACHE_MAX:
        _SESSION_SET_CACHE.popitem(last=False)
    return result


def _clear_session_set_cache():
    """Test hook; replay workers otherwise retain their bounded local cache."""
    _SESSION_SET_CACHE.clear()


def file_hash(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def load_frame(path):
    frame = pd.read_parquet(path)
    frame.index = pd.to_datetime(frame.index, utc=True)
    if frame.empty or frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
        raise ValueError(f'invalid chronological source: {path}')
    # This is derived execution metadata, not market data. Daily files can
    # omit it; concatenating them with old caches produces nullable flags that
    # would silently suppress flattening. Let the canonical backtester derive
    # one coherent session-close mask from timestamps for every input frame.
    return frame.drop(columns=['is_session_close'], errors='ignore')


def candidate_universe(manifest, limit, symbols=None):
    """Choose before observing any outcome; retain reasons for every omission."""
    groups = {}
    excluded = {}
    seen = set()
    allowed_symbols = set(symbols or ('NQ', 'MNQ'))
    for row in sorted(manifest['runs'], key=lambda item: item['id']):
        strategy, symbol = row['strategy_type_id'], row['instrument_id'].split('.')[0]
        params = row.get('parameters')
        reason = None
        if symbol not in allowed_symbols: reason = 'outside_bounded_instrument_cohort'
        elif strategy not in STABLE_STRATEGIES: reason = 'strategy_source_not_identical_at_decision'
        elif not isinstance(params, dict): reason = 'missing_parameters'
        elif params.get('base_timeframe', '1m') not in {'1m','2m','5m','10m','15m','30m','60m'}: reason = 'unsupported_timeframe'
        elif pd.Timestamp(row['run_timestamp'], tz='UTC') >= pd.Timestamp(CALIBRATION_DAY, tz='UTC'):
            reason = 'candidate_not_available'
        key = (strategy, symbol, json.dumps(params, sort_keys=True))
        if reason is None and key in seen: reason = 'duplicate_parameters'
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        seen.add(key)
        groups.setdefault((strategy, symbol), []).append(row)
    # Round robin avoids letting an arbitrary UUID prefix fill the whole test
    # with a single strategy family. No performance field affects sampling.
    selected = []
    while len(selected) < limit and any(groups.values()):
        for key in sorted(groups):
            if groups[key] and len(selected) < limit: selected.append(groups[key].pop(0))
    excluded['bounded_sample_remainder'] = sum(map(len, groups.values()))
    for strategy in {row['strategy_type_id'] for row in selected}:
        path = f'engine/src/strategies/{strategy}.py'
        previous = subprocess.check_output(['git', 'show', f'{HISTORICAL_REVISION}:{path}'], cwd=ROOT)
        if ast.dump(ast.parse(previous)) != ast.dump(ast.parse((ROOT / path).read_bytes())):
            raise ValueError(f'strategy changed since historical decision: {strategy}')
    return selected, excluded


def load_source_manifest(path: Path, symbols):
    """Load only source files explicitly attested by a versioned manifest."""
    payload = json.loads(path.read_text())
    if payload.get('schema') != 'historical-source-manifest/v1':
        raise ValueError('source manifest schema is unsupported')
    entries = payload.get('symbols')
    if not isinstance(entries, dict):
        raise ValueError('source manifest symbols are required')
    frames, receipts = {}, {}
    for symbol in symbols:
        entry = entries.get(symbol)
        if not isinstance(entry, dict) or entry.get('available') is not True:
            raise ValueError(f'source manifest does not attest availability for {symbol}')
        frames[symbol] = {}
        for block in ('calibration', 'holdout', 'outcomes'):
            spec = entry.get(block)
            if not isinstance(spec, dict) or spec.get('available') is not True or not isinstance(spec.get('path'), str):
                raise ValueError(f'source manifest {symbol}/{block} is incomplete')
            source = Path(spec['path'])
            if not source.is_file():
                raise ValueError(f'attested source is absent: {symbol}/{block}')
            expected_hash = spec.get('sha256')
            if not isinstance(expected_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_hash) or file_hash(source) != expected_hash:
                raise ValueError(f'attested source hash mismatch: {symbol}/{block}')
            receipt = spec.get('receipt')
            if not isinstance(receipt, dict) or not isinstance(receipt.get('path'), str) or not isinstance(receipt.get('sha256'), str):
                raise ValueError(f'attested source receipt is incomplete: {symbol}/{block}')
            receipt_path = Path(receipt['path'])
            if not receipt_path.is_file() or not re.fullmatch(r'[a-f0-9]{64}', receipt['sha256']) or file_hash(receipt_path) != receipt['sha256']:
                raise ValueError(f'attested source receipt hash mismatch: {symbol}/{block}')
            if not isinstance(spec.get('known_at'), str) or pd.isna(pd.to_datetime(spec['known_at'], utc=True, errors='coerce')):
                raise ValueError(f'attested source known_at is invalid: {symbol}/{block}')
            if block == 'outcomes' and spec.get('role') != 'outcome_only':
                raise ValueError(f'attested outcomes must be outcome_only: {symbol}')
            frames[symbol][block] = load_frame(source)
            receipts[f'{symbol}:{block}'] = spec
    return frames, file_hash(path), receipts


def validate_source_timing(receipts, symbols):
    for symbol in symbols:
        for block, decision in (('calibration', CALIBRATION_DAY), ('holdout', HOLDOUT_DAY)):
            known_at = pd.to_datetime(receipts[f'{symbol}:{block}']['known_at'], utc=True)
            if known_at > pd.Timestamp(decision, tz='UTC'):
                raise ValueError(f'{symbol}/{block} source known_at is after decision date')


def replay(row, frame, *, trade_start=None, timed=True):
    symbol = row['instrument_id'].split('.')[0]
    params = dict(row['parameters'])
    size = float(params.pop('contract_size', 1))
    config, _ = purchased_apex_50k_contracts(size, platform='tradovate')
    strategy = get_strategy(row['strategy_type_id'])
    base_tf = params.get('base_timeframe', '1m')
    required = list(strategy.required_timeframes)
    timeframes = list(dict.fromkeys((required if len(required) > 1 else [base_tf]) + ['1m']))
    if any(tf not in {'1m','2m','5m','10m','15m','30m','60m'} for tf in timeframes):
        raise ValueError('unsupported_timeframe')
    inputs = {timeframe: frame if timeframe == '1m' else resample_to_timeframe(frame, timeframe)
              for timeframe in timeframes}
    signals = strategy.generate_signals(inputs if len(required) > 1 or base_tf != '1m' else frame, params)
    signals, entry_offset_bars = align_signals_to_1m(
        signals, frame.index, base_timeframe=base_tf
    )
    if trade_start is not None:
        # Indicators may use past warmup, but outcome accounts start flat at
        # the declared decision instant, never with a pre-decision position.
        frame = frame.loc[frame.index >= trade_start]
        signals = signals.reindex(frame.index)
    backtester = VectorizedBacktester(build_instrument_backtest_config(
        symbol, ApexPhaseSimulator.INSTRUMENT_CONFIG[symbol], slippage_eta=0.1,
        historical_replay=False, fill_profile='baseline'))
    trades = backtester.run(frame, signals, tp_ticks=int(params.get('tp_ticks', 40)),
                           sl_ticks=int(params.get('sl_ticks', 20)),
                           entry_offset_bars=entry_offset_bars)
    if trades is None or trades.empty: return (), config
    if size != 1: trades = scale_trades_for_contract_size(trades, size, symbol)
    trades = trades.sort_values('CloseTime', kind='stable')
    costs = _transaction_costs_for_eval(trades)
    values, offsets, verified = _equity_paths_for_simulation(trades, backtester.equity_path_contract)
    if costs is None or not verified: raise ValueError('unverified_equity_paths_or_costs')
    days = trading_session_ordinals(trades['CloseTime'], config.session_calendar_id)
    entries = trading_session_ordinals(trades['EntryTime'], config.session_calendar_id)
    paths = (build_timed_paths(trades, frame.index, config.session_calendar_id, values, offsets, costs)
             if timed else tuple(TradePath(int(day), float(trades.iloc[i]['Profit']),
                 tuple(float(v) for v in values[offsets[i]:offsets[i+1]]), float(costs[i]))
                 for i, day in enumerate(days)))
    return paths, config


def recent_features(paths, day, window):
    recent = [p for p in paths if day - window <= p.session_day < day
              and getattr(p, 'entry_session_day', p.session_day) >= day - window
              and getattr(p, 'closed', True)]
    net = sum(p.terminal_profit for p in recent)
    balance = peak = drawdown = 0.0
    for path in recent:
        for point in path.path_points:
            peak = max(peak, balance + point)
            drawdown = max(drawdown, peak - balance - point)
        balance += path.terminal_profit
    return {'strength_score': proxy_score(net, drawdown, len(recent)),
            'net_drawdown': net / max(drawdown, 1.0), 'recent_net': net,
            'trades': len(recent), 'max_drawdown': drawdown}


def prior_features(row, frame, decision):
    cutoff = pd.Timestamp(decision, tz='UTC')
    frame = frame.loc[frame.index < cutoff]
    day = decision.toordinal()
    available = pd.Timestamp(row['run_timestamp']).date().toordinal()
    trading_start = pd.Timestamp(date.fromordinal(max(day - 365, available + 1)), tz='UTC')
    config, _ = purchased_apex_50k_contracts(float(row['parameters'].get('contract_size', 1)), platform='tradovate')
    # All inputs, including completed evaluation outcomes used as features,
    # stop before the historical decision. Censored starts retain bounds.
    first = max(day - 365, available + 1, int(trading_session_ordinals(frame.index[:1], config.session_calendar_id)[0]))
    # Demand coverage through the last completed market session before the
    # decision, not merely through the last row present in a stale source.
    decisions = [d.toordinal() for d in get_trading_days(date.fromordinal(first), decision - timedelta(days=1))]
    if not decisions:
        raise ValueError('no_prior_market_sessions')
    last = decisions[-1]
    observed = _cached_session_set(frame.index, config.session_calendar_id)
    missing = [date.fromordinal(day).isoformat() for day in decisions if day not in observed]
    if missing: raise ValueError('missing_prior_market_sessions:' + ','.join(missing))
    paths, config = replay(row, frame, trade_start=trading_start)
    quality = evaluate_quality(paths, decisions, config, data_end_day=last)
    total = quality.complete_count + quality.censored_count
    five = next(p for p in quality.deadlines if p.deadline_trading_sessions == 5)
    return {'prior_pass5_probability': five.lower_bound,
        'total_pass_rate': quality.pass_count / total,
        'failure_upper_bound': (quality.failure_count + quality.censored_count) / total,
        **recent_features(paths, day, 30),
        # Diagnostics only: never choose the ranking window on holdout outcomes.
        'recent_window_sensitivity': {str(window): recent_features(paths, day, window)
                                      for window in (21, 45)},
        'nonoverlap_blocks': quality.nonoverlapping_block_count}, asdict(quality)


def outcome(row, known_frame, future_frame, decision):
    start = pd.Timestamp(decision, tz='UTC')
    final_day = decision + timedelta(days=29)
    # Do not allow later source files to replace any historical feature bars.
    calendar = purchased_apex_50k_contracts(float(row['parameters'].get('contract_size', 1)), platform='tradovate')[0].session_calendar_id
    past = known_frame.loc[known_frame.index < start]
    future = future_frame.loc[future_frame.index >= start]
    future_ordinals = trading_session_ordinals(future.index, calendar)
    future = future.loc[future_ordinals <= final_day.toordinal()]
    frame = pd.concat([past, future]).sort_index()
    observed_dates = _cached_session_set(future.index, calendar)
    expected = get_trading_days(decision, final_day)
    missing = [d for d in expected if d.toordinal() not in observed_dates]
    if missing: raise ValueError('missing_outcome_market_sessions:' + ','.join(map(str, missing)))
    paths, config = replay(row, frame, trade_start=start)
    quality = evaluate_quality(paths, [decision.toordinal()], config, data_end_day=final_day.toordinal())
    result = quality.starts[0]
    five = next(p for p in quality.deadlines if p.deadline_trading_sessions == 5)
    return {'pass5': bool(five.passed_count), 'failure': result.status == 'failed',
        'expired': result.status == 'expired', 'max_drawdown': result.max_drawdown,
        'outcome_end': pd.Timestamp(final_day + timedelta(days=1), tz='UTC').isoformat(),
        'status': result.status, 'deadline_probabilities': [asdict(item) for item in quality.deadlines]}


def _init_worker(frames):
    global _WORKER_FRAMES
    _WORKER_FRAMES = frames


def _candidate_job(payload):
    """Run one candidate; all policy/backtest logic remains in existing helpers."""
    index, row = payload
    frames = _WORKER_FRAMES
    candidate_rows, candidate_failures = [], []
    symbol = row['instrument_id'].split('.')[0]
    for block, decision in [('calibration', CALIBRATION_DAY), ('holdout', HOLDOUT_DAY)]:
        try:
            features, evidence = prior_features(row, frames[symbol][block], decision)
            prior = frames[symbol][block].loc[
                frames[symbol][block].index < pd.Timestamp(decision, tz='UTC')]
            try:
                cash_paths, cash_config = replay(
                    row, prior, trade_start=pd.Timestamp(decision - timedelta(days=365), tz='UTC'),
                    timed=False)
                legacy = prior_legacy_cash_baseline(
                    cash_paths, cash_config, decision.toordinal(), symbol,
                    float(row['parameters'].get('contract_size', 1)))
            except ValueError as exc:
                legacy = {'status': 'unavailable', 'reason': str(exc)}
            result = outcome(row, frames[symbol][block], frames[symbol]['outcomes'], decision)
            candidate_rows.append({
                'id': row['id'], 'decision_at': pd.Timestamp(decision, tz='UTC').isoformat(),
                'diversity_key': f"{row['strategy_type_id']}:{symbol}:{row['parameters'].get('session', 'GLOBEX')}",
                'features_known_at_decision': features, 'outcome': result, 'block': block,
                'prior_evidence': evidence, 'legacy_cash': legacy})
        except ValueError as exc:
            candidate_failures.append({'id': row['id'], 'block': block, 'reason': str(exc)})
    return index, candidate_rows, candidate_failures


def run(args):
    from src.config import get_settings
    run_config = {'candidate_limit': args.limit, 'workers': args.workers,
        'calibration_day': CALIBRATION_DAY.isoformat(), 'holdout_day': HOLDOUT_DAY.isoformat(),
        'htf_entry_index_fix': get_settings().htf_entry_index_fix,
        'runner_sha256': file_hash(Path(__file__))}
    manifest = json.loads(args.manifest.read_text())
    winner_cohort = None
    if args.winner_cohort:
        winner_cohort = json.loads(args.winner_cohort.read_text())
        available = {str(row['run_id']): row for row in winner_cohort['winners']}
        manifest = dict(manifest, runs=[row for row in manifest['runs'] if row['id'] in available])
    symbols = tuple(dict.fromkeys(s.strip().upper() for s in args.symbols.split(',') if s.strip()))
    if not symbols:
        raise ValueError('at least one symbol is required')
    candidates, exclusions = candidate_universe(manifest, args.limit, symbols)
    # Checkpoints are written before replay completes; create the destination
    # once so a valid nested output path cannot fail mid-run.
    args.output.parent.mkdir(parents=True, exist_ok=True)
    frames, source_manifest_hash, source_receipts = load_source_manifest(args.source_manifest, symbols)
    validate_source_timing(source_receipts, symbols)
    rows, failures = [], []
    payloads = list(enumerate(candidates))
    if args.workers == 1:
        _init_worker(frames)
        results = map(_candidate_job, payloads)
        executor = None
    else:
        executor = ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context('fork'), initializer=_init_worker, initargs=(frames,))
        results = (future.result() for future in as_completed(
            [executor.submit(_candidate_job, payload) for payload in payloads]))
    try:
        completed = 0
        for index, candidate_rows, candidate_failures in results:
            rows.extend(candidate_rows)
            failures.extend(candidate_failures)
            completed += 1
            # Sort after every completion so a checkpoint is deterministic even
            # when worker completion order varies.
            rows.sort(key=lambda item: (item['id'], item['block']))
            failures.sort(key=lambda item: (item['id'], item['block'], item['reason']))
            checkpoint = {'rows': rows, 'exclusions': failures}
            args.output.with_suffix('.checkpoint.json').write_text(json.dumps(checkpoint, allow_nan=False))
            print(json.dumps({'completed_candidates': completed, 'candidates': len(candidates),
                              'rows': len(rows), 'excluded': len(failures)}), flush=True)
    finally:
        if executor is not None:
            executor.shutdown(wait=True)
    calibration = [r for r in rows if r['block'] == 'calibration']
    holdout = [r for r in rows if r['block'] == 'holdout']
    report = compare(calibration, holdout) if calibration and holdout else {'status': 'insufficient_observations'}
    report.update({'contract_version': 'discovery-historical-experiment/v3',
        'manifest_hash': file_hash(args.manifest), 'historical_strategy_revision': HISTORICAL_REVISION,
        'source_manifest_hash': source_manifest_hash, 'symbols': list(symbols),
        'run_config': run_config,
        'candidate_cohort_hash': file_hash(args.winner_cohort) if args.winner_cohort else None,
        'candidate_scope': 'original_discovery_filters_passed' if winner_cohort else 'all_archived_runs_diagnostic_only',
        'input_hashes': {symbol: {block: source_receipts[f'{symbol}:{block}']['sha256']
            for block in ('calibration', 'holdout', 'outcomes')} for symbol in frames},
        'rule_version': EVALUATION_RULE_VERSION,
        'rule_availability': {'status': 'requires_independent_numeric_contract_review',
            'historical_source_revision': HISTORICAL_REVISION,
            'current_replay_model': 'corrected_intraday_paths_and_causal_HTF_resampling',
            'derived_session_flags': 'recomputed_from_timestamp_by_canonical_session_close_mask'},
        'candidate_count': len(candidates), 'population_exclusions': exclusions,
        'replay_exclusions': failures, 'rows': rows,
        'validation_status': 'requires_independent_evidence_and_policy_review',
        'limitations': ['One calibration and one holdout decision date; strategy outcomes are correlated.',
            'Historical evidence is reconstructed; source receipt verification remains a separate review gate.']})
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--winner-cohort', type=Path)
    parser.add_argument('--sources', type=Path, default=Path('/tmp'))
    parser.add_argument('--source-manifest', type=Path, required=True)
    parser.add_argument('--symbols', default='NQ,MNQ')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=50)
    parser.add_argument('--workers', type=int, default=1)
    parsed = parser.parse_args()
    if isinstance(parsed.workers, bool) or parsed.workers < 1 or parsed.workers > 8:
        parser.error('--workers must be an integer from 1 through 8')
    run(parsed)
