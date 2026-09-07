# Equity-path historical audit

`engine/scripts/audit_equity_path_scores.py` is an offline, read-only comparison tool for one caller-supplied historical JSON export. It has no database, network, broker, allocation, rescore, or production-data write path.

## Run

```bash
python3 engine/scripts/audit_equity_path_scores.py export.json > comparison.json
python3 engine/scripts/audit_equity_path_scores.py export.json --output comparison.json
python3 engine/scripts/audit_equity_path_scores.py export.json --drawdown-type intraday
```

The input is schema version `1` with source exactly `read-only historical export`, a capital denominator, ISO window bounds, instrument metadata, observed one-minute OHLCV bars, and `eval` or `PA` candidates. The exact input bytes are SHA-256 digested into `input_sha256`. Only configured Apex account sizes are accepted.

`--drawdown-type` applies to both eval and PA simulations. Its default is `eod`, matching the confirmed deployed 50K reconstruction binding: `$50,000` account, `$3,000` eval target, `$2,000` trailing distance, and `$1,000` EOD daily-loss limit. The bound reconstruction settings are `realistic_fill=false`, `conservative_tp_fill=false`, `tod_slippage=false`, and a one-time numeric per-side legacy fee table value. `intraday` is an explicit counterfactual option; it is not a claim about the deployed PA configuration.

No production data is embedded. Keep exports outside the repository.

## Corrected `equity-path-v1` contract

`Profit` is one-contract net P&L. The auditor infers the one known round-trip cost as:

`directional(entry-to-exit price delta) × point_value − Profit`

It must be finite and non-negative. `parameters.contract_size` is validated metadata only. PA simulation ratios use the explicit known trade basis of one contract and never rescale the recorded `Profit`.

Observed bars must have strictly increasing unique timestamps, finite positive OHLC values, internally consistent OHLC, and finite non-negative volume. Exchange closures and other timestamp gaps outside held trades are allowed. Every minute from a trade's observed entry bar through its observed exit bar must be present; a missing held minute makes that candidate ineligible. The auditor never synthesizes an unobserved bar. Trade times must be non-overlapping, ordered, and satisfy `ExitTime == CloseTime`.

Held bars follow the conservative chronology `open → favorable extreme → adverse extreme → close`; entry costs are reflected once in net path values. Gross MAE is derived without adding that transaction cost again. `TP`, `SL`, `SESSION_CLOSE`, and `DATA_END` are the only accepted exit reasons. A terminal session/data-end exit includes terminal open, favorable, and adverse extrema before the known fill when neither bracket touched. It is rejected if either modeled bracket touched first. A target or stop accepts a recorded adverse fill worse than its trigger; it does not require invented half-tick equality. A gap stop may be no better than the terminal open. A terminal bar touching both modeled stop and target remains explicitly ambiguous/ineligible because OHLC cannot establish execution order.

The corrected arrays are passed directly to the selected equity-path simulator. Evaluation scoring calls the production `score_for_eval(eval_result, market_edge)` with a market edge computed from reconstructed `Profit`/`CloseTime`, the complete observed evaluated-bar session calendar, and the configured account denominator.

## Optional legitimate legacy comparison

Supply a reviewed local old `apex.py` and its known lowercase 40-hex revision:

```bash
python3 engine/scripts/audit_equity_path_scores.py export.json \
  --baseline-source /local/reviewed/issue1678/apex.py \
  --baseline-revision 0123456789abcdef0123456789abcdef01234567
```

The source is loaded as a cached, hash-named dynamic module and registered in `sys.modules` before execution. Failed loads are removed from `sys.modules`. The report records the exact source SHA-256. The trusted baseline's own simulation and score helpers calculate legacy outputs.

If the trusted baseline signature supports `transaction_costs`, it receives the inferred, finite, row-aligned costs. Costs are never replaced with zeros. This avoids fabricating an EOD baseline result when an optional-cost API would otherwise accept `None` and fail closed.

Legacy MAE is prominently labeled `reconstructed_exit_bar_ohlc_gross`: a terminal-bar-only reconstruction, not observed legacy MAE and not corrected accumulated MAE. Eval old/new scores share the same reconstructed trade/session market-edge basis for the path-only counterfactual. This does not relabel a historical statistical-contract difference as a path effect.

## Output and limits

Each candidate records eligibility, failure reasons, corrected account metrics, and an optional baseline comparison. Eval and PA rank partitions are separate; ties receive stable shared ranks. `changed_comparable_outcomes` reports numerical old/new score changes for every comparable candidate, including partial comparison sets. `ranking_changes` reports rank changes among comparable candidates. `ranking_changed` is only a complete-history aggregate and is `null` whenever any candidate is ineligible or lacks a working baseline.

This audit cannot recover unexported legacy MAE or prove intrabar order beyond its conservative/ambiguous contract. It does not modify allocations or downstream rankings.
