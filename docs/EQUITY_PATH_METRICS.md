# Equity-path historical audit

`engine/scripts/audit_equity_path_scores.py` is a pure offline, read-only comparison tool for one caller-supplied historical JSON export. It has no database, network, broker, allocation, rescore, or production-data write path.

## Run

```bash
python3 engine/scripts/audit_equity_path_scores.py export.json > comparison.json
python3 engine/scripts/audit_equity_path_scores.py export.json --output comparison.json
```

The input is schema version `1` with source exactly `read-only historical export`, a capital denominator, ISO window bounds, instrument metadata and one-minute OHLCV bars, plus `eval` or `PA` candidates and their recorded trades. The tool digests the exact input bytes with SHA-256 and returns that digest in `input_sha256`. It accepts only configured Apex account sizes. The 50K evaluation is explicitly EOD: target `$3,000`, trailing distance `$2,000`, and the confirmed EOD daily-loss limit `$1,000`. PA uses the existing Apex configuration and intraday path simulator.

No production data is embedded. Provide exports outside the repository; do not add them to fixtures or documentation.

## Corrected `equity-path-v1` contract

Each trade is reconstructed from its entry/exit fills and the observed one-minute bars. `Profit` is treated as one-contract net P&L even if `parameters.contract_size` differs. The auditor infers only this known round-trip net cost:

`directional(entry-to-exit price delta) × point_value − Profit`

The inferred cost must be finite and non-negative. The contract-size metadata is used only for PA scaling, never to multiply recorded P&L.

Bars must be strictly increasing, unique, continuous one-minute coverage, and cover every entry and exit. Trade times must be unique and increasing; `ExitTime` must equal `CloseTime`. Terminal reconstructed P&L must equal recorded `Profit`. Invalid OHLC, costs, time coverage, brackets, or fill consistency make the entire candidate explicitly ineligible with a reason; the tool never drops inconvenient trades.

For a held bar, the conservative chronology is `open → favorable extreme → adverse extreme → close`. Costs are charged at entry. The terminal bar is truncated at the recorded exit. A target exit permits adverse-before-target only; a stop exit permits favorable-before-stop only. A true gap stop exits at the terminal open without later extrema. Positive finite `sl_ticks`, `tp_ticks`, and instrument `tick_size` define the modeled levels. If one terminal OHLC bar touches both stop and target, its order cannot be established from OHLC and the candidate is ambiguous/ineligible rather than assigned invented exact ticks.

The corrected arrays are passed directly to `run_equity_path_eval_batch` or `run_equity_path_pa_batch`, with session dates from `_session_date_ordinals`. Output account metrics are versioned `equity-path-v1`.

## Optional legitimate legacy comparison

Current `run_eval_sim_batch` is not a legacy baseline. To compare, supply a reviewed local old `apex.py` and its known lowercase 40-hex revision:

```bash
python3 engine/scripts/audit_equity_path_scores.py export.json \
  --baseline-source /local/reviewed/issue1678/apex.py \
  --baseline-revision 0123456789abcdef0123456789abcdef01234567
```

The source is loaded only as an explicit trusted local code input, under a unique module name. The report records SHA-256 of its exact source bytes and invokes its actual legacy simulation functions. It never accepts executable source from the JSON and never uses a subprocess.

The original historical MAE was not exported. For an available legacy source, the report labels its comparison MAE as `reconstructed_exit_bar_ohlc_net`: an observed terminal-bar-only adverse price reconstruction. It is not observed old MAE and is never the corrected accumulated MAE. This limitation, missing baseline availability, and all ineligible candidates make `ranking_changed` `null`; no strong historical-ranking claim is made. With a complete comparable set, eval and PA rankings are separate and tied scores receive the same rank with stable input order.

## Output and limits

Each candidate includes mode, instrument, source counts, eligibility, ambiguity count, failure reasons, and corrected metrics. Old/new metrics, scores, and ranks appear only for candidates with an explicit working baseline. `changed_comparable_outcomes` is populated only when the complete comparison is legitimate.

This is an audit artifact, not a backtester or an automatic scoring workflow. It cannot prove intrabar ordering beyond the documented conservative contract, cannot recover an unexported legacy MAE series, and does not change allocations or downstream rankings.
