import discovery_historical_sensitivity as sensitivity


def row(ident, values, outcome=True, strategy='trend', instrument='NQ'):
    return {'id': ident, 'block': 'holdout', 'diversity_key': ident,
            'legacy_cash': {'status': 'observed', 'net_cash_distribution': values},
            'outcome': {'pass5': outcome, 'failure': False, 'expired': False},
            'strategy': strategy, 'instrument': instrument}


def test_cash_variants_rank_without_using_outcomes():
    rows = [row('mean-winner', [1, 1, 1000]), row('median-winner', [40, 40, 40])]
    assert sensitivity._cash_value(rows[0], 'mean') > sensitivity._cash_value(rows[1], 'mean')
    assert sensitivity._cash_value(rows[0], 'median') < sensitivity._cash_value(rows[1], 'median')
    result = sensitivity.analyze({'contract_version': 'v2', 'manifest_hash': 'abc', 'rows': rows})
    assert result['cash_outlier_sensitivity']['mean']['ids'] == ['mean-winner', 'median-winner']
    assert result['cash_outlier_sensitivity']['leave_largest_out']['ids'][0] == 'median-winner'


def test_missing_cohort_and_date_window_are_explicitly_unidentified():
    result = sensitivity.analyze({'rows': [row('x', [1])]})
    assert result['near_parameter_sensitivity']['status'] == 'unidentifiable'
    assert result['date_window_sensitivity']['status'] == 'not_computed'


def test_near_parameters_join_original_run_ids():
    rows = [row('a', [1], strategy='trend'), row('b', [2], strategy='trend'), row('c', [3], strategy='mr')]
    cohort = {'winners': [
        {'run_id': 'a', 'run_parameters': {'window': 10, 'sl_ticks': 20}, 'run_strategy': 'trend', 'run_instrument': 'NQ'},
        {'run_id': 'b', 'run_parameters': {'window': 11, 'sl_ticks': 20}, 'run_strategy': 'trend', 'run_instrument': 'NQ'},
        {'run_id': 'c', 'run_parameters': {'window': 10, 'sl_ticks': 20}, 'run_strategy': 'mr', 'run_instrument': 'NQ'},
    ]}
    summary = sensitivity.analyze({'rows': rows}, cohort)['near_parameter_sensitivity']
    assert summary['analyzed_candidates'] == 3
    assert summary['candidates_with_one_parameter_neighbor'] == 2
