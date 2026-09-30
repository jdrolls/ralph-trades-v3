# September 24–29 signal-suppression dispositions

The three Category I trackers cover four strategies. Fresh bars alone did not
prove that a source was eligible to submit an order. Investigation used the
retained post-market reports, parity sidecar, system executor journal, and
read-only application database queries.

| Tracker/date | Strategy | Root cause and disposition |
| --- | --- | --- |
| #2021 / September 24 | 1308, CL | The historical copier-route latch denied six reconstructed signals. Four had exact marker credit; the remaining two lacked exact post-close coverage. The activation/rearm policy was subsequently removed by #2023 / PR #2024. Historical missing receipts are not retroactively credited. |
| #2021 / September 24 | 1326, NG | A short opened at 14:55:11 UTC, closed at 14:58:46 for a $1,200 loss, and triggered the configured daily-loss stop at 14:58:47. The audit retained nearby counterfactual signals to protect its trade-matching checks. Their actionable closes, rather than their bucket-start labels, determine whether the stop applied. |
| #2030 / September 28 | 1308, CL | Three of four reconstructed signals have exact historical route-halt markers; the 17:12 UTC actionable close has only neighboring markers. #2023 supersedes the former entry veto without inventing historical continuity. |
| #2030 / September 28 | 1315, NG | The 19:25 UTC actionable close occurred while the Apex pre-entry path reported `intraday_apex_equity_unavailable`. #2022 removes that discretionary veto from authorized activation. |
| #2041 / September 29 | 913, GC | The first signal filled at 15:45:51 UTC and exited at 15:54:29. The executor retained its open ledger position after the broker exit and blocked the 16:00, 16:30 and 18:15 actionable closes. #2026 repaired the exact native entry/exit attribution for position 21824 and released the stale strategy position on September 30. |
| #2041 / September 29 | 1308, CL | Two of four reconstructed signals received exact route-halt marker credit; the other two retained unproven-continuity receipts. The former veto is superseded by #2023. |
| #2041 / September 29 | 1315, NG | The 18:15, 18:20 and 18:25 UTC actionable closes occurred during the same unavailable-equity entry veto. #2022 is the live behavior fix. |

For strategy 1315, the account identity, size and activation time were populated.
Its equity snapshots stopped after September 25 and resumed on September 30;
other account streams continued. This establishes a telemetry gap, not an
invented account balance. The retired veto must remain visible as forensic
context, and cannot excuse an unexplained submission or be counted as a broker
rejection. Missing telemetry remains an operator diagnostic under #2022.

Historical replay is sensitive to later parquet changes. The September 29 GC
reproduction used the exact attested live 1m ledger and pre-session context after
the current overlapping parquet rows disagreed with that ledger. It reproduced
the four original signals. No conflicting source was silently accepted.

Stop-window replay, nearby-fill protection and stop assessment use the same
actionable bar-close convention. A signal closing after operator re-enable or
lifecycle release remains an unexplained miss even when its bar started during
the stop. Unsupported timeframe evidence cannot justify suppressing a signal.

The change retains configured positive daily-loss stops, graduation/payout
stops, operator disable, selected session/position behavior, and actual broker
restrictions. It neither submits test orders nor changes strategy parameters.
The current unrelated #2042 incident cleanup and its strict global-flat restart
gate must finish before the integrated live executor release is declared complete.

Close the trackers only after the required live behavior release and per-strategy
dispositions are verified. A historical explanation is not a claim that a later
broker or ledger incident has recovered.
