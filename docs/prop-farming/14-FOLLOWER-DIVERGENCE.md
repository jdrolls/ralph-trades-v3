# Follower Divergence — Triage & Operator Playbook

> **Status:** Active. Authored 2026-05-19 after the Strategy 56 / APEX2573690000054 / M2K
> incident (GitHub issue #326). Pairs with gotcha #88 in `docs/GOTCHAS.md`.

## What a "follower divergence" alert really means

A "follower divergence" fires when the sim master's net position differs from a
real-money copy-trade follower's net position for the same strategy + base symbol.
The alert is a *symptom*, not a *cause*. Three causes that share the same
detection signature:

| Cause | Frequency | Self-resolving? | Operator action |
|---|---|---|---|
| **A. Broker-side PARTIAL fill of a working SL/TP bracket** | Most common on micros (M2K, MES, MNQ, MCL) | YES — broker eventually completes the order | None. Watch broker GUI; alert dedup will resolve. |
| **B. Genuine rejected SL/TP order at the broker** | Rare. Bulenox/Rithmic on blown account hits this. | NO | Flatten manually on broker GUI. Investigate broker connectivity / account status. |
| **C. Copy-trade replication latency exceeded the 10s anti-flap window** | Goat Tradovate at >8s propagation (gotcha #84) | YES — broker catches up | None. If alerts keep firing on same firm, widen the anti-flap delays. |
| **D. The instrument is not selected in the Apex Copier for that follower** | Structural since the copier's mid-2026 update (gotcha #103, issue #1243) | NO — silent forever | Add the instrument to the follower's copier list on `nt-windows`. |

**Default operator response: open the broker GUI for the follower account and
look at "Working orders" for that symbol.** This single observation
disambiguates A vs B vs C in seconds.

**Cause D does not look like the others and this playbook will not find it.** A/B/C all assume
the follower took *some* position that then diverged. In D the follower never receives the order
at all, so there is no divergence to triage — `nt_executions` simply has no mirror rows while the
sim master fills normally, and the follower's `nt_account_snapshots` keep arriving on schedule.
If the follower side is *empty* rather than *different*, stop reading this doc and check the NT
Copier's per-account instrument list first (gotcha #103).

## Escalation: the copy-leg halt (issue #1432)

The executor arms a strategy-level copy-leg halt after **N consecutive fired
follower-divergence alerts** on the same `(strategy, follower)` pair with no
intervening resolve. Fired matters: each alert is behind the 30-minute dedup
window, so the default of `3` means roughly 90 minutes of continuously
unresolved divergence rather than three poll ticks.

While armed, the halt blocks **NEW entries on the source seat only**. Exits,
reconciliation, orphan remediation, session flattening, and every flatten path
remain unaffected; the halt never flattens a position. Set
`RALPH_FOLLOWER_DIVERGENCE_HALT_STREAK=0` to disable it and restore alert-only
behavior.

An equal broker-net comparison is a resolve only when it is informative: a
clean read with a non-zero sim-master net and no divergent followers proves that
the live copy leg replicated an open position. A clean all-flat comparison is
non-informative; it proves neither leg can currently be observed, not that the
mirror is alive. On 2026-08-06, strategy 803's flat gaps reset the old counter
after each alert, requiring 7 alerts over 173 minutes to arm instead of about 3
alerts / 90 minutes; its halt then cleared after 25 minutes on a flat read.

The retained streak expires after
`RALPH_FOLLOWER_DIVERGENCE_STREAK_TTL_MINUTES` (default `180`; `0` disables
expiry). An armed halt clears immediately on an informative resolve. The
`RALPH_FOLLOWER_DIVERGENCE_HALT_CLEAR_MINUTES` default is `0`, so an all-flat
read cannot release it without positive copy-leg proof (apart from
strategy/follower removal or executor restart). A non-zero override restores the
legacy timed release after that many quiet minutes; those releases record
`reason='divergence_quiet_dwell'`, while positively proven resolves retain
`reason='divergence_resolved'`.

For diagnosis, grep the executor journal for `copy_leg_halt_activated` and
`copy_leg_halt_cleared`; the durable audit rows use
`nt_rejection_events.event_type='follower_divergence_halt'`. The reference case
is 2026-08-04: disconnected Bulenox follower `BX-M103090070163` generated 10
unresolved alerts from 09:49 through 14:35 MT, leaving roughly five hours of
unmirrored source trading. Cause D above — an instrument omitted from the Apex
Copier's per-follower list — creates the same never-resolving follower-empty
signature and is the other failure this halt catches.

## Why CRITICAL — Follower Has No Stop is misleading

The CRITICAL severity tag fires when `sim_pos == 0 AND follower_pos != 0`. The
old alert text said "likely protective stop rejected." That text was wrong about
the *most common* scenario:

In a partial fill (A), the protective stop is *still working* at the broker; the
broker is just chewing through it in pieces. The follower is exposed only for the
remaining quantity, the SL is still defending against runaway loss at the
configured SL price, and most cases self-heal within 5-10 minutes when liquidity
returns.

The new alert text (V4.1.44, issue #326) names partial-fill as the most likely
cause and instructs the operator to check the broker GUI before flattening.

## The 2026-05-19 M2K reference case

Used as the canonical receipt for this gotcha. Reproduce by querying:

```sql
SELECT id, account, instrument, side, price, quantity,
  nt_time AT TIME ZONE 'America/Denver' AS nt_time_mt,
  classification
FROM nt_executions
WHERE account = 'APEX2573690000054'
  AND instrument = 'M2K JUN26'
  AND nt_time BETWEEN '2026-05-19 13:30:00+00' AND '2026-05-19 14:30:00+00'
ORDER BY nt_time;
```

Key observations:

1. The 07:49:03 follower fill (qty=1 @ 2746.9) and the 07:54:29 follower fill
   (qty=1 @ 2747.1) share the same broker order id `494267341216`. They are
   parts 1 and 2 of the **same SL bracket order**, not separate orders.
2. The sim master got an instant qty=2 fill at 07:49:04 — single broker order
   completed in one tick, fully closing the sim position.
3. `nt_rejection_events` shows ONE row (`event_type=follower_divergence`,
   `action_taken=telegram_sent`) — no auto-flatten attempt, no broker
   rejection record.
4. Final daily P&L for the account: $0.00 net realized; the second leg of the
   SL filled $1 worse than the first (the entire slippage cost of the partial
   fill on a 1-contract micro).

## `action_taken` vocabulary on `nt_rejection_events`

Effective 2026-08-04 (ralph #1414):

- `telegram_sent`: the naked-follower branch paged the operator.
- `recorded_no_remediation`: a non-naked divergence was observed; no auto-flatten
  applies because the sim is not flat, and no page is sent beyond the warning log.
- `ct_closeposition_sent`, `ct_closeposition_failed`, and
  `ct_closeposition_exception:*`: `auto_flatten_attempt` rows only.
- Empty/NULL is a defect signal, not a benign default. Pre-2026-08-04 non-naked
  rows legitimately may be empty, so historical queries must date-scope.

## Account-name keying: broker-side tables use COALESCE(broker_account_name, name)

The two tables the executor keys on the **sim master** — `nt_executions.account`
and `nt_rejection_events.sim_account` — carry the broker-facing name, so consumers
must join the same way:

```sql
AND ne.account = COALESCE(sa.broker_account_name, sa.name)
```

Verified live 2026-08-05: for `sim_accounts.id=70` both tables hold only the
unhyphenated form (`nt_executions` 76 rows, `nt_rejection_events` 34 rows under
`SimCT-Apex3`; zero rows under `SimCT-Apex-3`). `nt_account_snapshots` is **not**
in this class — it has no `account` column and is keyed on `account_name`, the
*follower*/prop account from `live_strategies.real_account_name`, so it needs no
`sim_accounts` join at all.

The one live deliberate divergence is `sim_accounts.id=70`: Ralph's canonical
`SimCT-Apex-3` maps to NinjaTrader/CrossTrade's `SimCT-Apex3`. Do **not**
"correct" `broker_account_name` to add the hyphen; NinjaTrader/CrossTrade genuinely
uses the unhyphenated form. Under #1414 item 3, this convention fixed the
fill-parity query in `engine/src/jobs/fill_parity_check.py`, the sim-master-fill
subquery in `scripts/check_copy_trade_silent.ts`, and its operator-runbook copy in
`docs/prop-farming/14-NEW-ACCOUNT-CHECKLIST.md`. The source guard
`engine/tests/test_1414_sim_account_join_convention.py` keeps bare-`sa.name`
broker-side joins from returning.

## Backfill review of the 817 pre-2026-08-04 divergence events (#1414 item 5)

This review answers #1414 item 5 and needs no code, but living only in a GitHub
comment made it invisible to the repo.

**Counts are an as-of-2026-08-04 snapshot; the population is still growing.**
Re-probed 2026-08-05 the total was **833** (`telegram_sent` 527 across 30
strategies, through 2026-08-05). The load-bearing figure — the 306 empty-`action_taken`
rows spanning 2026-07-13→2026-08-03 — was unchanged, as was the zero-bench result.
Reproduce with:

```sql
SELECT CASE WHEN sa.role='bench' THEN 'bench' ELSE 'live' END AS cohort,
       COALESCE(NULLIF(r.action_taken,''),'(empty)') AS act,
       count(*) AS n, count(DISTINCT r.strategy_id) AS strategies,
       min(r.detected_at)::date AS lo, max(r.detected_at)::date AS hi
  FROM nt_rejection_events r
  LEFT JOIN sim_accounts sa
         ON r.sim_account = COALESCE(sa.broker_account_name, sa.name)
 WHERE r.event_type='follower_divergence'
 GROUP BY 1,2 ORDER BY 1,2;
```

- All 817 `follower_divergence` rows since 2026-05-04 are the **LIVE** cohort;
  zero are bench rows.
- 511 rows have `action_taken='telegram_sent'`: the naked
  `sim_pos==0 && follower_pos!=0` class across 29 strategies, from 2026-05-04
  through 2026-07-31. These paged an operator in real time; the missing control
  was the daily attestation, not the alert.
- 306 rows have empty `action_taken`: the non-naked class across 13 strategies,
  from 2026-07-13 through 2026-08-03. This is the genuinely unobserved subset.
  Its 2026-07-13 start aligns with #800 removing the routine non-naked page, so
  the dark window is roughly three weeks, not the three months implied by the
  issue title.
- Sampling the live-seat subset found no missed fidelity bug. The concentration
  is broker-side partial-fill/latency noise on Goat and Tradeify seats:
  `SimCT-Goat-2` (82 rows), `SimCT-Tradeify-2` (71), `SimCT-Tradeify-3` (57),
  `SimCT-Apex-1` (50), `SimCT-Tradeify-1` (47), and `SimCT-Goat-3` (46). This
  is the self-resolving Cause A/C class documented in this playbook.
- Two data-quality oddities are logged for follow-up and deliberately out of
  scope here: a `follower_account` literal with an inline annotation
  (`BX103090-02 (→ BX-M103090052061)`), and `SimCT-Goat-1` appearing under both
  `GFTEEJONATHAN40240` and `GFTEEODJONATHAN40240` across a rename.

## Why we keep `RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE=false`

Documented decision per issue #326 acceptance criteria:

| Scenario | What happens with `false` (current) | What happens with `true` |
|---|---|---|
| **A. Partial fill** (this issue) | Broker completes the SL at the stop price. Slippage = whatever the second leg fills at. | We close at market, walking the bid through the offer. Slippage almost always ≥ what the broker would have given us by completing the SL; also adds round-trip commissions. |
| **B. Rejected stop** | Position runs uncapped until operator manually flattens. ~Minutes of risk on a real-money account. | Position closes at market within seconds of the alert. Damage capped. |
| **C. Replication latency** | Alert clears on its own when the follower fill propagates. No action. | We close a position that was about to mirror correctly anyway. Round-trip cost for nothing. |

**A is by far the most common path; flipping `true` to defend against the rare
B harms us on every A.** The current default is correct. We may revisit this
on a per-firm or per-instrument basis once the new audit step (below) gives us
a population-level partial-fill rate per firm.

The override path remains available for high-risk moments — set the env var
before a known-volatile event (FOMC, NFP) where B is more likely, then unset
it after.

### The three-condition remediation gate (issue #1475, 2026-08-06)

The table above describes what `true` *used* to mean: an unconditional market close
on the first fired alert. That is no longer what the flag does. `true` now arms a
gate that only reaches `closeposition` on scenario **B**:

1. **Settle window + reconfirm** (covers **C**). The flatten decision waits
   `ralph_copy_aware_flatten_settle_s` (default 15s) and then re-reads through
   `_check_follower_divergence` — which carries its own 3s anti-flap re-read — and
   proceeds only if the follower is *still* naked (`sim_pos == 0 and follower_pos != 0`).
   A divergence that self-resolves inside the window sends nothing.
2. **Working-order check** (covers **A**). CT `/orders` is queried for the follower
   account; if any working order with remaining quantity exists on that instrument,
   the flatten is refused — the broker is mid-execution and closing at market is
   strictly worse (gotcha #88's 5m25s partial fill would have fired through a settle
   window alone, since a working bracket persists for *minutes*).
3. **Only then** is it treated as B and `closeposition` sent.

Both no-op legs fail **closed**: a degraded/failed CT re-read
(`settle_reconfirm_read_degraded`) and an unreadable `/orders`
(`working_order_check_failed:<Error>`) both refuse to flatten. Every outcome writes an
`auto_flatten_attempt` row to `nt_rejection_events` with the verdict in `action_taken`
(`resolved_during_settle` | `working_order_present:<ids>` | `settle_reconfirm_read_degraded`
| `working_order_check_failed:<Error>` | `ct_closeposition_sent` | `ct_closeposition_failed`
| `ct_closeposition_exception:<Error>`), so the A:B:C population is directly queryable.

**The CRITICAL naked-follower page is unaffected** — it fires immediately, on the alert
path; only the flatten decision is scheduled behind the settle window.

**This gate is the precondition for re-enabling, not a re-enable.** The code default
stays `false`. Deciding whether `true` should ever be *global* rather than per-firm still
needs the per-firm partial-fill rate the #326 record asks for, which depends on #1414.

This is the same safety contract as the #1379 copy-aware master-flatten path
(`_reconcile_followers_after_master_flatten`); both now read the settle window through
`StrategyExecutor._flatten_settle_seconds()` so they cannot drift apart again.

## Detection cadence

`_check_and_track_follower_divergences` is called from three places in
`engine/src/live/executor.py`:

1. **`_post_bracket_follower_check`** — fires at T+20s and T+50s relative to a
   new bracket placement on the sim master (`_post_bracket_follower_check`).
   Anti-flap window 10s (gotcha #84). Covers entries, not exits.
2. **Post-close check** — after a source position closes, checks at T+5s and
   T+15s. This catches a follower that only partially mirrored the exit without
   waiting for the periodic reconciler. Tasks are retained until completion;
   failures are logged and never affect close/P&L persistence.
3. **`_reconcile_positions`** — every 300s during active sessions, walks every
   `live_strategy` with `follower_accounts`. Covers exits and any drift the
   bracket-fired path missed.

The post-close path was added after issue #975 reproduced a source exit where
the funded follower remained open by one contract. It improves detection only:
`RALPH_AUTO_FLATTEN_FOLLOWER_DIVERGENCE` remains `false`, so the existing
anti-flap, deduplication, and operator-triage policy is unchanged.

## Audit step (PostMarketCheck)

`~/.claude/skills/PostMarketCheck/Workflows/Audit.md` now includes Step 3i:
"Follower-Divergence Triage" that classifies each `nt_rejection_events` row
with `event_type='follower_divergence'` from the audited session into one of
{partial_fill_resolved, rejection_unresolved, replication_latency,
unclassified} by cross-referencing the `nt_executions` timeline:

- **partial_fill_resolved**: a follower fill on the same broker order ID landed
  *after* the divergence detection time, completing the original quantity →
  category A.
- **rejection_unresolved**: the original entry's full quantity was never closed
  by a broker fill matching the SL/TP bracket order ID → category B. Files a
  P1 issue with the broker order ID + transcript link.
- **replication_latency**: a follower fill landed within `propagation_delay`
  seconds of the divergence detection (firm-specific from gotcha #84) →
  category C. Counted but not alerted.
- **unclassified**: nothing matches. Files a follow-up issue for hand triage.

Output appended to the Telegram daily summary and to
`PAI/MEMORY/WORK/{slug}/follower-divergence-audit.md`.

## Open follow-ups

- **FU-1**: Establish a per-firm baseline partial-fill rate (A) once 30+ days
  of `nt_rejection_events` accumulate post-audit-step. If rate exceeds 1% of
  trades on a firm, consider widening SL bracket size on the *follower side
  only* to give the broker more room.
- **FU-2**: Consider firm-specific `AUTO_FLATTEN` overrides — Bulenox/Rithmic
  blown accounts produce reliable B-class rejections, while Apex/Tradovate
  produces almost-exclusively A-class partial fills. A configuration key like
  `follower_firms.<firm>.auto_flatten = true` keyed off the firm would let us
  protect against B on the slow firms without harming us on the fast ones.

## Cross-references

- gotcha #84 (Goat Tradovate propagation delay; the >8s anti-flap fix)
- gotcha #87 (BLOWN ACCOUNT signature on Rithmic — the canonical B case)
- gotcha #88 (this incident — the canonical A case)
- `engine/src/live/executor.py:_check_follower_divergence` (detection)
- `engine/src/live/executor.py:_handle_follower_divergences` (dedup + alert + optional auto-flatten)
- `engine/src/live/executor.py:_notify_follower_divergence` (Telegram payload)
- issue #326 (this issue)
