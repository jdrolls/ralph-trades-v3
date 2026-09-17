#!/usr/bin/env python3
"""Capture fee-independent, source-backed evaluation research for review.

Attended read-only capture: no publications, winners, accounts or orders are
written. Historical edge state is copied into the artifact for audit, while
technical inventory and corrected replay determine whether a row is captured.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import MutableMapping

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'engine'), str(ROOT / 'scripts')]

from sqlalchemy import text
from evaluation_publisher import (CandidateExclusion, classify_inventory,
    inventory_query, source_revision, _jsonable, load_replay_checkpoint,
    save_replay_checkpoint)
from src.core.apex import _equity_paths_for_simulation, _transaction_costs_for_eval
from src.core.apex_evaluation_product import purchased_apex_50k_contracts
from src.core.discovery_products import DISCOVERY_EVALUATION_PRODUCTS, discovery_product_pairs
from src.core.evaluation_quality import evaluate_quality, subset_quality
from src.core.firm_configs import get_firm_config, score_winner_all_firms_batched
from src.core.firm_instrument_matrix import DISALLOWED, availability
from src.database.connection import get_db
from src.utils.trading_calendar import trading_session_ordinals, get_trading_days
from discovery_timed_paths import PreparedBarClock, build_timed_paths, prepare_bar_clock


@dataclass(frozen=True)
class _ScenarioClock:
    """Calendar-specific clocks shared by every product in one replay.

    A replay's verified equity paths and bar index are immutable inputs.  The
    Discovery products currently share one session calendar, but keeping
    this cache keyed by calendar preserves correctness if a product later uses
    a different session boundary.
    """

    paths: tuple
    end_day: int
    decisions: tuple[int, ...]


def _build_scenario_clock(replay, calendar, values, offsets, costs, *, bar_clock=None):
    """Build the expensive timed-path/session clock once per calendar."""
    import pandas as pd

    frame = replay['trades'].copy()
    frame['CloseTime'] = pd.to_datetime(frame['CloseTime'], utc=True)
    frame = frame.sort_values('CloseTime', kind='stable')
    paths = build_timed_paths(
        frame, replay['market_bar_index'], calendar, values, offsets, costs,
        clock=bar_clock,
    )
    cutoff = pd.to_datetime(replay['data_end_timestamp'], utc=True)
    cutoff_session = int(
        trading_session_ordinals(pd.DatetimeIndex([cutoff]), calendar)[0]
    )
    end_day = cutoff_session - 1
    decisions = tuple(_required_market_session_days(
        replay['dataset_provenance']['start'], cutoff, calendar
    ))
    return _ScenarioClock(paths=paths, end_day=end_day, decisions=decisions)


def digest(value):
    return hashlib.sha256(json.dumps(_jsonable(value), sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _increment(counts, key):
    key = str(key)
    counts[key] = counts.get(key, 0) + 1


def _full_inventory_population_scope(inventory, eligible, report, *, inventory_hash,
                                     attempted_at, completed_at):
    """Describe the captured universe without referring to a prior publication.

    This scope is deliberately derived from the frozen inventory and replay
    outcomes.  A prior publication is a useful source for a backfill, but it
    must not silently become the denominator for a full-universe capture.
    """
    instruments = {}
    for row in inventory:
        _increment(instruments, row.get('instrument_id'))
    winner_exclusions = {}
    for entry in report['excluded']:
        for reason in entry.get('reasons', []):
            _increment(winner_exclusions, reason)
    scenarios_by_firm = {}
    scenario_exclusions_by_firm = {}
    scenario_exclusions_by_reason = {}
    dataset_hashes = set()
    source_cutoffs = set()
    scenario_count = 0
    scenario_exclusion_count = 0
    for candidate in report['candidates']:
        source = candidate.get('source') or {}
        if source.get('dataset_hash'):
            dataset_hashes.add(str(source['dataset_hash']))
        if candidate.get('data_end'):
            source_cutoffs.add(str(candidate['data_end']))
        for scenario in candidate.get('scenarios', []):
            scenario_count += 1
            product = scenario.get('product') or {}
            _increment(scenarios_by_firm, product.get('firm'))
        for exclusion in candidate.get('scenario_exclusions', []):
            scenario_exclusion_count += 1
            product = exclusion.get('product') or {}
            _increment(scenario_exclusions_by_firm, product.get('firm'))
            _increment(scenario_exclusions_by_reason, exclusion.get('reason'))
    return {
        'contract_version': 'discovery-population-scope/v1',
        'kind': 'full_inventory',
        'purpose': 'daily_full_universe_discovery',
        'inventory_hash': inventory_hash,
        'inventory_count': len(inventory),
        'eligible_count': len(eligible),
        'attempted_count': len(eligible),
        'completed_count': len(report['candidates']) + len(report['excluded']),
        'attempted_at': attempted_at,
        'completed_at': completed_at,
        'coverage': {
            'product_catalog_count': len(report['product_catalog']),
            'scenario_count': scenario_count,
            'scenario_exclusion_count': scenario_exclusion_count,
            'scenarios_by_firm': scenarios_by_firm,
            'scenario_exclusions_by_firm': scenario_exclusions_by_firm,
        },
        'counts': {
            'instruments': instruments,
            'winner_exclusions_by_reason': winner_exclusions,
            'scenario_exclusions_by_reason': scenario_exclusions_by_reason,
        },
        'dataset_identities': sorted(dataset_hashes),
        'source_cutoffs': sorted(source_cutoffs),
    }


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


def _required_market_session_days(data_start, data_end, calendar_id):
    """Return the exact session decisions used by product evaluation.

    This intentionally mirrors the historical guard in
    ``_evaluate_product_scenario``.  Keeping the calculation in one place is
    important: the preflight must not reject a snapshot that the reference
    evaluator would accept, and it must not accept one that the evaluator
    would later classify as incomplete.
    """
    import pandas as pd

    cutoff = pd.to_datetime(data_end, utc=True)
    end_day = int(trading_session_ordinals(
        pd.DatetimeIndex([cutoff]), calendar_id
    )[0]) - 1
    first_day = int(trading_session_ordinals(
        pd.DatetimeIndex([pd.to_datetime(data_start, utc=True)]), calendar_id
    )[0])
    decisions = get_trading_days(
        date.fromordinal(max(first_day, end_day - 364)),
        date.fromordinal(end_day),
    )
    return [day.toordinal() for day in decisions]


def _product_context(winner, product, sizing):
    """Resolve the exact compatibility checks used by scenario evaluation."""
    try:
        config = (purchased_apex_50k_contracts(sizing, platform=product.platform)[0]
                  if product.firm == 'apex'
                  else get_firm_config(product.firm, product.account_size))
    except (KeyError, TypeError, ValueError) as exc:
        return None, None, 'unsupported_product_config', str(exc)
    instrument_availability = availability(product.firm, winner['instrument_id'])
    if instrument_availability.state == DISALLOWED:
        return None, instrument_availability, 'unsupported_instrument', instrument_availability.provenance
    compatible = (
        sizing <= float(config.eval_max_contracts)
        and winner['instrument_id'].split('.')[0] not in getattr(config, 'suspended_instruments', set())
    )
    if not compatible:
        return config, instrument_availability, 'incompatible_contract_size_or_instrument', ''
    return config, instrument_availability, None, ''


def _load_preflight_frame(winner, data_loader):
    """Load the exact 1m evidence frame used by the corrected scorer.

    Invalid strategy/instrument inputs return ``None`` so the scorer preserves
    its established, more specific error precedence. An empty DataFrame is a
    successfully resolved strategy/instrument with no pinned market data and
    remains eligible for the fail-closed coverage exclusion.
    """
    import pandas as pd
    from src.core.apex import ApexPhaseSimulator
    from src.strategies import get_strategy

    instrument_id = str(winner.get('instrument_id') or '')
    base_symbol = instrument_id.split('.')[0]
    if base_symbol not in ApexPhaseSimulator.INSTRUMENT_CONFIG:
        return None
    try:
        strategy = get_strategy(winner.get('strategy_type_id'))
    except (TypeError, ValueError):
        return None
    parameters = winner.get('parameters')
    parameters = parameters if isinstance(parameters, dict) else {}
    base_timeframe = parameters.get('base_timeframe', '1m')
    is_mtf = (hasattr(strategy, 'required_timeframes')
              and len(strategy.required_timeframes) > 1)
    try:
        if is_mtf or base_timeframe != '1m':
            timeframes = list(set(
                (strategy.required_timeframes if is_mtf else [base_timeframe])
                + ['1m']
            ))
            data = data_loader.get_multi_timeframe_data(
                base_symbol, timeframes
            )
            frame = data.get('1m') if isinstance(data, dict) else None
        else:
            frame = data_loader.get_data(base_symbol)
        return frame if isinstance(frame, pd.DataFrame) else None
    except Exception:
        # The corrected scorer owns data-load error classification. Do not
        # replace a transient/load failure with a deterministic exclusion.
        return None


def _batch_bar_clock(
    frame,
    calendar_id: str,
    *,
    timed_clock_cache: MutableMapping[tuple[str, str], PreparedBarClock] | None,
    instrument: str,
) -> PreparedBarClock:
    """Get the instrument-local clock shared by preflight and timed paths.

    A cache entry is deliberately validated against the current frame on every
    use. This makes a reused cache fail closed if a worker accidentally mixes
    data generations or instruments in one batch.
    """
    key = (instrument, calendar_id)
    clock = timed_clock_cache.get(key) if timed_clock_cache is not None else None
    if clock is None:
        clock = prepare_bar_clock(frame.index, calendar_id)
        if timed_clock_cache is not None:
            timed_clock_cache[key] = clock
    elif not clock.matches(frame.index, calendar_id):
        raise RuntimeError("prepared bar clock cache identity mismatch")
    return clock


def preflight_market_session_coverage(
    winner,
    frame,
    *,
    timed_clock_cache: MutableMapping[tuple[str, str], PreparedBarClock] | None = None,
):
    """Build deterministic per-product coverage outcomes before backtesting.

    ``frame`` is the immutable snapshot's real 1-minute data for the winner's
    instrument.  The preflight performs no strategy signal generation or
    backtest.  Compatibility is evaluated first, matching the reference
    scenario path; only compatible products are then checked for required
    market sessions.  A caller can safely use ``eligible_products`` to decide
    whether an expensive shared replay is worth starting.
    """
    import pandas as pd

    try:
        sizing = float(winner['parameters'].get('contract_size', 1))
    except (ValueError, TypeError, AttributeError) as exc:
        raise CandidateExclusion('incompatible_contract_size', str(exc)) from exc
    if not math.isfinite(sizing) or sizing <= 0:
        raise CandidateExclusion('incompatible_contract_size', 'contract size must be positive and finite')

    symbol = str(winner['instrument_id']).split('.')[0].upper()
    frame = frame if frame is not None else pd.DataFrame()
    decisions = []
    eligible_products = []
    coverage_by_calendar = {}
    if not frame.empty:
        data_start = frame.index.min()
        data_end = frame.index.max()

    for product in DISCOVERY_EVALUATION_PRODUCTS:
        product_dict = product.as_dict()
        config, _, reason, detail = _product_context(winner, product, sizing)
        if reason:
            decisions.append({
                'product': product_dict,
                'status': 'excluded',
                'reason': reason,
                'detail': detail,
            })
            continue
        if frame.empty:
            # A missing partition is an unsupported snapshot for this
            # instrument, not a successful zero-trade replay.  The immutable
            # receipt preflight should normally catch it; this branch keeps a
            # direct attended capture fail-closed and deterministic.
            decisions.append({
                'product': product_dict,
                'status': 'excluded',
                'reason': 'unsupported_instrument',
                'detail': f'no verified 1m market data for {symbol}',
            })
            continue
        calendar_id = config.session_calendar_id
        coverage = coverage_by_calendar.get(calendar_id)
        if coverage is None:
            required = _required_market_session_days(
                data_start, data_end, calendar_id
            )
            bar_clock = _batch_bar_clock(
                frame, calendar_id, timed_clock_cache=timed_clock_cache,
                instrument=symbol,
            )
            observed = frozenset(int(day) for day in bar_clock.session_ordinals)
            coverage = (tuple(required), observed,
                        tuple(sorted(set(required) - observed)))
            coverage_by_calendar[calendar_id] = coverage
        required, observed, missing = coverage
        if missing:
            detail = json.dumps({
                'session_calendar': calendar_id,
                'expected_session_count': len(required),
                'observed_session_count': len(observed),
                'missing_session_days': list(missing),
            }, sort_keys=True)
            decisions.append({
                'product': product_dict,
                'status': 'excluded',
                'reason': 'missing_market_sessions',
                'detail': detail,
            })
            continue
        eligible_products.append(product_dict)
        decisions.append({
            'product': product_dict,
            'status': 'eligible',
            'reason': None,
            'detail': '',
        })
    return {
        'instrument': symbol,
        'products': decisions,
        'eligible_products': eligible_products,
        'exclusions': [decision for decision in decisions if decision['status'] == 'excluded'],
    }


def _evaluate_product_scenario(
    replay, winner, product, *, sizing, values, offsets, costs, clock=None,
    clock_cache=None, bar_clock: PreparedBarClock | None = None,
):
    import pandas as pd
    config = (purchased_apex_50k_contracts(sizing, platform=product.platform)[0]
              if product.firm == 'apex'
              else get_firm_config(product.firm, product.account_size))
    if config.drawdown_type != product.drawdown_type:
        raise RuntimeError(
            f'discovery catalog/config drawdown mismatch for {product.firm}: '
            f'{product.drawdown_type} != {config.drawdown_type}'
        )
    if replay.get('market_bar_index') is None:
        raise CandidateExclusion(
            'missing_market_bar_clock',
            f"session_calendar={config.session_calendar_id}; market_bar_index is absent",
        )
    if clock is None and clock_cache is not None:
        clock = clock_cache.get(config.session_calendar_id)
    if clock is None:
        if bar_clock is None:
            clock = _build_scenario_clock(
                replay, config.session_calendar_id, values, offsets, costs,
            )
        else:
            clock = _build_scenario_clock(
                replay, config.session_calendar_id, values, offsets, costs,
                bar_clock=bar_clock,
            )
        if clock_cache is not None:
            clock_cache[config.session_calendar_id] = clock
    paths = clock.paths
    end_day = clock.end_day
    decisions = clock.decisions
    observed = replay.get('market_session_days', {}).get(config.session_calendar_id)
    if not isinstance(observed, list):
        raise CandidateExclusion(
            'missing_market_sessions',
            json.dumps({
                'session_calendar': config.session_calendar_id,
                'expected_session_count': len(decisions),
                'observed_session_count': None,
                'missing_session_days': decisions,
            }, sort_keys=True),
        )
    missing = sorted(set(decisions) - set(observed))
    if missing:
        raise CandidateExclusion(
            'missing_market_sessions',
            json.dumps({
                'session_calendar': config.session_calendar_id,
                'expected_session_count': len(decisions),
                'observed_session_count': len(set(observed)),
                'missing_session_days': missing,
            }, sort_keys=True),
        )
    quality_result = evaluate_quality(paths, decisions, config, data_end_day=end_day)
    quality = asdict(quality_result)
    post_discovery = {'status': 'unavailable', 'reason': 'missing_candidate_availability_or_parameter_identity'}
    if (winner.get('discovered_at') and winner.get('backtest_end')
            and winner.get('run_parameters') == winner.get('parameters')):
        known = max(pd.to_datetime(winner['discovered_at'], utc=True),
                    pd.to_datetime(winner['backtest_end'], utc=True))
        known_day = int(trading_session_ordinals(pd.DatetimeIndex([known]), config.session_calendar_id)[0])
        forward_decisions = [day for day in decisions if day > known_day]
        if forward_decisions:
            post_discovery = {'status': 'measured',
                'scope': 'post_discovery_corrected_replay_not_live_forward_test',
                'known_at': known.isoformat(),
                'quality': asdict(subset_quality(
                    quality_result, forward_decisions, data_end_day=end_day,
                ))}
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
        'product': product.as_dict(),
        'fully_observed_through_day': end_day,
        'market_session_coverage': {'status': 'no_missing_session_dates',
            'session_calendar': config.session_calendar_id,
            'expected_session_count': len(decisions),
            'observed_session_count': len(set(observed)),
            'missing_session_days': missing,
            'limitation': 'Session-date coverage does not certify every intraday minute.'},
        'quality': quality, 'post_discovery': post_discovery,
        'recent': {'window_calendar_days': 30, 'start_day': end_day - 29,
            'scope': 'completed_trades_entered_and_exited_inside_window',
            'end_day': end_day, 'net_profit': net, 'trades': len(recent),
            'max_drawdown': drawdown, 'status': 'insufficient' if len(recent) < 10
                else 'observed_positive' if net > 0 else 'observed_nonpositive'},
    })


def replay_candidate(winner, *, data_loader=None,
                     timed_clock_cache: MutableMapping[tuple[str, str], PreparedBarClock] | None = None):
    import pandas as pd
    try:
        sizing = float(winner['parameters'].get('contract_size', 1))
    except (ValueError, TypeError) as exc:
        raise CandidateExclusion('incompatible_contract_size', str(exc)) from exc
    if not math.isfinite(sizing) or sizing <= 0:
        raise CandidateExclusion('incompatible_contract_size', 'contract size must be positive and finite')
    # The refresh worker supplies a cache scoped to one instrument-local
    # batch. A local fallback keeps attended/single-candidate callers just as
    # efficient without allowing clocks to survive beyond the candidate.
    clock_cache = timed_clock_cache if timed_clock_cache is not None else {}
    clock_instrument = str(winner.get('instrument_id') or '').split('.')[0].upper()
    if data_loader is not None:
        # Coverage is checked before signal generation/backtesting.  If every
        # compatible product is incomplete, account for each product in the
        # candidate exclusion and avoid the expensive replay entirely.
        preflight_frame = _load_preflight_frame(winner, data_loader)
        if preflight_frame is not None and preflight_frame.empty:
            raise RuntimeError(
                f"pinned market data unavailable for {winner['instrument_id']}"
            )
        preflight = (preflight_market_session_coverage(
            winner, preflight_frame, timed_clock_cache=clock_cache,
        )
                     if preflight_frame is not None else None)
        if preflight is not None and not preflight['eligible_products']:
            raise CandidateExclusion(
                'no_compatible_discovery_product',
                json.dumps({'scenario_exclusions': preflight['exclusions']}, sort_keys=True),
            )
    result = score_winner_all_firms_batched(winner['winner_id'], discovery_product_pairs(),
        (winner['strategy_type_id'], winner['instrument_id'], winner['parameters'],
         winner.get('apex_potential_score', 0), winner['winner_mode']), backtest_only=True,
        data_loader=data_loader)
    replay = result.get('__backtest__')
    if not replay:
        meta = result.get('__meta__') or {}
        if meta.get('trade_count') == 0:
            # ``no_backtest_trades`` remains the winner-level result whenever
            # at least one compatible product had complete session coverage.
            # Missing sessions win only when no product could be evaluated;
            # otherwise the per-product coverage exclusions remain part of the
            # later scenario reconciliation rather than masking a no-trade
            # replay.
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
    costs = _transaction_costs_for_eval(frame)
    values, offsets, verified = _equity_paths_for_simulation(frame, replay['equity_path_contract'])
    if costs is None or not verified:
        raise CandidateExclusion('missing_verified_equity_paths')
    cutoff = pd.to_datetime(replay['data_end_timestamp'], utc=True)
    scenarios = []
    scenario_exclusions = []
    scenario_clocks = {}

    def clock_for(calendar_id: str) -> PreparedBarClock | None:
        # Preserve the product-local CandidateExclusion emitted by
        # _evaluate_product_scenario when a replay has no market clock.
        if replay.get('market_bar_index') is None:
            return None
        return _batch_bar_clock(
            pd.DataFrame(index=replay['market_bar_index']), calendar_id,
            timed_clock_cache=clock_cache, instrument=clock_instrument,
        )

    for product in DISCOVERY_EVALUATION_PRODUCTS:
        config, instrument_availability, compatibility_reason, compatibility_detail = _product_context(
            winner, product, sizing
        )
        if compatibility_reason:
            exclusion = {'product': product.as_dict(), 'reason': compatibility_reason}
            if compatibility_detail:
                exclusion['detail'] = compatibility_detail
            scenario_exclusions.append(exclusion)
            continue
        try:
            scenario = _evaluate_product_scenario(
                replay, winner, product, sizing=sizing, values=values, offsets=offsets, costs=costs,
                clock_cache=scenario_clocks,
                bar_clock=clock_for(config.session_calendar_id),
            )
        except CandidateExclusion as exc:
            # Coverage is product/calendar specific.  One firm's unavailable
            # sessions must remain an explicit scenario outcome, not discard a
            # candidate whose other products have complete evidence.
            scenario_exclusions.append({
                'product': product.as_dict(),
                'reason': exc.reason,
                'detail': exc.detail,
            })
            continue
        scenario['instrument_availability'] = {
            'state': instrument_availability.state,
            'provenance': instrument_availability.provenance,
        }
        scenarios.append(scenario)
    if not scenarios:
        raise CandidateExclusion(
            'no_compatible_discovery_product',
            json.dumps({'scenario_exclusions': scenario_exclusions}, sort_keys=True),
        )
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
        'sizing': sizing, 'session': 'GLOBEX',
        'data_start': replay['dataset_provenance']['start'], 'data_end': cutoff,
        'source': replay['dataset_provenance'],
        'execution_contract': replay['backtest_execution_contract'],
        'scenarios': scenarios,
        'scenario_exclusions': scenario_exclusions,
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
    report = {'contract_version': 'discovery-capture/v2', 'source_revision': revision,
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'inventory_count': len(inventory), 'inventory_hash': inventory_hash,
        'product_catalog': [product.as_dict() for product in DISCOVERY_EVALUATION_PRODUCTS],
        'initial_eligible_count': len(eligible), 'excluded': excluded, 'candidates': [],
        'policy_validation_status': 'not_evaluated',
        'sampling': {'horizon_calendar_days': 30, 'window_calendar_days': 365,
            'starts': 'market_session_decisions_including_no_trade_sessions',
            'cash_horizon_required': False, 'execution_certificate_required': False}}
    checkpoint_path = Path(args.checkpoint) if args.checkpoint else Path(f'{args.output}.checkpoint.json')
    checkpoint = load_replay_checkpoint(
        checkpoint_path, source_revision=revision,
        inventory_manifest_hash=inventory_hash, inventory_count=len(inventory),
        replay_context_hash='discovery-capture-v2-all-firms',
    )
    # Reuse one loader so the coverage preflight and corrected replay observe
    # the same source snapshot without re-reading each instrument.
    from src.data.loader import DataLoader
    data_loader = DataLoader()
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
            value = replay_candidate(winner, data_loader=data_loader)
            report['candidates'].append(value)
            completed[str(winner['winner_id'])] = {'status': 'replayed', 'value': value}
        except CandidateExclusion as exc:
            report['excluded'].append({'winner_id': winner['winner_id'],
                'reasons': [exc.reason], 'detail': exc.detail})
            completed[str(winner['winner_id'])] = {'status': 'excluded', 'reasons': [exc.reason], 'detail': str(exc)}
        if (index + 1) % 25 == 0:
            save_replay_checkpoint(
                checkpoint_path, source_revision=revision,
                inventory_manifest_hash=inventory_hash, inventory_count=len(inventory),
                replay_context_hash='discovery-capture-v2-all-firms',
                completed=completed,
            )
    save_replay_checkpoint(
        checkpoint_path, source_revision=revision,
        inventory_manifest_hash=inventory_hash, inventory_count=len(inventory),
        replay_context_hash='discovery-capture-v2-all-firms', completed=completed,
    )
    if len(report['candidates']) + len(report['excluded']) != len(inventory):
        raise RuntimeError('inventory reconciliation failed')
    report['population_scope'] = _full_inventory_population_scope(
        inventory, eligible, report, inventory_hash=inventory_hash,
        attempted_at=report['captured_at'], completed_at=datetime.now(timezone.utc).isoformat(),
    )
    report['artifact_hash'] = digest(report)
    output = Path(args.output)
    temporary = output.with_suffix(output.suffix + '.tmp')
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + '\n')
    temporary.replace(output)
    print(json.dumps({'output': str(output), 'candidates': len(report['candidates']),
        'excluded': len(report['excluded']), 'published': False}))


if __name__ == '__main__':
    main()
