# Session-return metrics contract

`session-return-v2` is the canonical metric contract for discovery, market-edge scoring, and DSR inputs. Each `runs.raw_results` payload stores `metric_contract`, `session_metrics`, and `dsr_inputs`; a winner links to its run. Results without this metadata are legacy results and must not be silently mixed with this contract.

## Contract

- A session uses the versioned `cme-globex` trading-session calendar in `America/New_York`; a timestamp at or after 18:00 belongs to the next session-ending date. Inputs are parsed as UTC before conversion, including DST transitions.
- Net `Profit` is summed per session and divided by a fixed, persisted capital denominator: the configured Apex account size for that evaluation. Equity starts at that same amount.
- Evaluated bars are the primary calendar evidence. Each observed session gets a return, including observed flat sessions. No weekend, holiday, or absent-market-data session is fabricated. Trades outside the evidenced calendar invalidate the metrics.
- A caller retaining already validated session-ending labels may supply those labels instead of bars. Without either calendar source, only trade-evidenced sessions are measured, and the sample is not DSR-eligible.
- Sharpe is `mean(session_return) / sample_std(session_return, ddof=1) * sqrt(252)`. DSR receives the unannualized per-session Sharpe exactly once.
- Sortino has target zero and uses `sqrt(mean(min(session_return, 0)^2))` across all observations. The denominator is therefore the target downside semideviation, not the standard deviation of losses. A zero denominator returns `0.0` with `sortino_status="no_downside"`; it never invents a multiplier.
- Drawdown starts at the fixed initial capital origin and is reported in dollars and as dollars divided by that denominator.
- DSR requires at least four calendar-verified, finite, nonconstant session returns. Sharpe retains `ddof=1`; DSR moments use finite empirical standardized central moments: skewness is `m3 / m2^(3/2)` and Pearson kurtosis is `m4 / m2^2`, where each central moment uses divisor `N`. This estimator has Pearson kurtosis at least one, unlike an unbiased small-sample excess-kurtosis estimator that can be negative.
- The public low-level DSR boundary accepts only finite real scalar statistics and non-boolean integral trial and observation counts. Complex, boolean, nested, non-finite, and overflowed inputs are ineligible rather than coerced. A one-ULP Pearson-inequality roundoff at the empirical two-point boundary remains eligible.

The canonical four-observation DSR fixture is session P&L `[100, -50, 75, -25]` on four evidenced sessions with capital `1000`. It demonstrates that sample Sharpe uses `ddof=1` while the forwarded skewness and Pearson kurtosis use the documented empirical central moments.

`status`, `sharpe_status`, `sortino_status`, and `dsr_status` expose empty, malformed, calendar-invalid, insufficient, constant, no-downside, and ineligible conditions. Zero-denominator outcomes are explicit: constant returns produce `sharpe_status="constant_returns"`, and no downside produces `sortino_status="no_downside"`. These states never manufacture DSR confidence.

## Offline historical comparison

Run the read-only replay only with a local export:

```bash
python3 engine/scripts/audit_session_metrics.py input.json output.json
```

Input schema:

```json
{
  "capital_denominator": 50000,
  "candidates": [
    {
      "candidate_id": "candidate-a",
      "trades": [{"CloseTime": "2026-01-05T20:00:00Z", "Profit": 125.0}],
      "evaluated_bars": ["2026-01-05T20:00:00Z"]
    }
  ]
}
```

`evaluated_bars` is optional, but omitting it cannot establish flat-session inclusion or DSR eligibility. The output records versioned old and new metrics, both rankings, and `ranking_changed`. The entrypoint opens no database connection, authenticates nowhere, and performs no network operation.

No private historical export is included in source, fixtures, or this document. A coordinator must execute the replay against the supplied representative historical export, retain the output artifact, and review ranking changes before allocation changes. That operational replay remains required evidence; unit fixtures are not historical-impact proof.

## Consumer boundaries

`runs.metric_version` and `winners.metric_version` carry the metric contract tag.
`NULL` means legacy scores computed with the old per-trade convention.
The leaderboard surfaces them as `winner_metric_version` and `run_metric_version`,
and `/api/leaderboard` accepts a `metric_version` filter (matches the winner tag).
`/api/live/winners-available` surfaces `metric_version`. Never rank or compare
scores across versions without separating them first.
