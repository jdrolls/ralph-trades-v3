import discovery_historical_sensitivity as sensitivity


def row(ident, values, outcome=True, strategy='trend', instrument='NQ'):
    return {'id': ident, 'block': 'holdout', 'diversity_key': ident,
            'legacy_cash': {'status': 'observed', 'net_cash_distribution': values},
            'outcome': {'pass5': outcome, 'failure': False, 'expired': False, 'max_drawdown': 1., 'outcome_end': '2026-07-31T00:00:00Z'},
            'decision_at': '2026-07-01T00:00:00Z',
            'strategy': strategy, 'instrument': instrument}


def test_cash_variants_rank_without_using_outcomes():
    rows = [row('mean-winner', [1, 1, 1000]), row('median-winner', [40, 40, 40])]
    assert sensitivity._cash_value(rows[0], 'mean') > sensitivity._cash_value(rows[1], 'mean')
    assert sensitivity._cash_value(rows[0], 'median') < sensitivity._cash_value(rows[1], 'median')
    result = sensitivity.analyze({'contract_version': 'v2', 'manifest_hash': 'abc', 'rows': rows})
    assert result['cash_outlier_sensitivity']['mean']['ids'] == ['mean-winner']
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


def test_fixed_policy_window_sensitivity_uses_calibrated_thresholds_without_retuning():
    base = {'prior_pass5_probability': .5, 'total_pass_rate': 1., 'failure_upper_bound': 0.,
            'strength_score': 1., 'net_drawdown': 1., 'recent_net': 10., 'trades': 20,
            'max_drawdown': 1., 'nonoverlap_blocks': 2,
            'recent_window_sensitivity': {
                '21': {'strength_score': 2., 'net_drawdown': 2., 'recent_net': 20., 'trades': 20, 'max_drawdown': 1.},
                '45': {'strength_score': .1, 'net_drawdown': .1, 'recent_net': -1., 'trades': 20, 'max_drawdown': 1.},
            }}
    rows = [row('a', [1]), row('b', [1])]
    for item in rows:
        item['features_known_at_decision'] = dict(base)
    report = {'calibration': {'thresholds': {'min_trades': 10, 'max_failure_upper_bound': .5,
                                               'max_drawdown': 1500., 'min_blocks': 1}}, 'rows': rows}
    result = sensitivity.analyze(report)['fixed_policy_window_sensitivity']
    assert result['21']['status'] == 'observed'
    assert result['45']['status'] == 'observed'
    assert result['45']['n'] == 0
