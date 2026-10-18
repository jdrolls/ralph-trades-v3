# Execution parity: trade-changing control matrix

Issue [#1901](https://github.com/jdrolls/ralph-trades-v3/issues/1901), part B (scope items 2, 6 and 7).

This document lists every code path that can change a trade between the backtest that selected a strategy and what the live executor sends. That covers paths that suppress, flatten, cancel, retry, resize, drop or close. Each control has a classification, a faithful-mode answer and a test owner.

It does not change runtime behavior. Findings are listed for routing and are not fixed here.

- **Audited revision:** `1f5a5a02` (origin/main, 2026-10-09). This is also the revision deployed on ralph-live.
- **Line numbers drift.** Each row also names its function. If a line number is wrong, search for the function.

## How to read the matrix

### Classes (issue #1901 item 2)

| Class | Meaning |
|---|---|
| **a** | Part of the frozen strategy. The backtest does the same thing. |
| **b** | A modeled product, broker, exchange or firm constraint, or a lifecycle stop the owner has sanctioned (see below). |
| **c** | A response to a specific technical fault: stale or missing data, a broker reject, unresolved order state, an orphan, or a failed flatten. |
| **d** | Discretionary behavior that the backtest does not have. |
| **obs** | Observe-only or inert. It is computed or alerted but changes no trade. These rows are listed so nobody mistakes them for gates. |

### Owner-sanctioned stops

[`docs/prop-farming/19-ACTIVATION-CONTRACT.md`](prop-farming/19-ACTIVATION-CONTRACT.md) (#2022) defines exactly three intentional lifecycle stops:

1. configured graduation or payout;
2. a positive configured per-seat daily-loss limit (DLL);
3. an explicit operator disable.

These are absent from the vectorized strategy backtest, so strictly they are (d). They are marked **d†** below and listed separately under Findings as sanctioned, not as defects.

Billion-dollar or disabled loss-limit settings are intentional. Nothing in this document recommends re-arming them.

### Faithful mode

Faithful mode is `settings.ralph_live_backtest_faithful`, read into `RiskManager._backtest_faithful` (`risk.py:172`, property `risk.py:835`). Production ralph-live sets `RALPH_LIVE_BACKTEST_FAITHFUL=true` (verified read-only 2026-10-09).

The flag was originally consumed in exactly **one** place: `StrategyExecutor._live_only_entry_block` (`executor.py:5582`, `if self.risk.backtest_faithful: return None`). That check bypasses three gates: cooldown, max entries per day and the 30-minute close window.

#2177 adds another consumer: `_sl_overlap_strips_bracket` (`executor.py`), read in `_send_order_now`. In faithful mode a signal-bar SL overlap no longer strips the bracket (DS-11) or arms the flatten-on-fill (FL-03). The entry goes out with its designed bracket and is held, as the backtest does. The predicate needs the literal `True` flag.

`risk.can_trade` never reads the flag; `risk.py:180` only logs it. Every other control below is therefore **active in faithful mode**. A docstring or comment saying "faithful" is not proof of a bypass, and this audit found no other bypass.

## Related records (linked, not duplicated)

- [`docs/prop-farming/19-ACTIVATION-CONTRACT.md`](prop-farming/19-ACTIVATION-CONTRACT.md): the #2022 activation contract. Diagnostics no longer veto orders; the three sanctioned stops are listed above.
- [`docs/analysis/2021-2030-2041-signal-suppression.md`](analysis/2021-2030-2041-signal-suppression.md): the September suppression incidents for seats 1308, 1326, 1315 and 913. Causes were the retired copier-route latch, a DLL stop, the removed Apex intraday veto, and a stale ledger position (#2026).
- [`docs/BACKTEST_EXECUTION_CONTRACT.md`](BACKTEST_EXECUTION_CONTRACT.md): the #1900 cost and fill contract (`engine/src/backtest/execution_profile.py`).
- [`docs/NT_ENTRY_FINALITY.md`](NT_ENTRY_FINALITY.md) and [`docs/NT_BRACKET_PLACEMENT_GAP.md`](NT_BRACKET_PLACEMENT_GAP.md): native finality and bracket-placement background.
- `docs/GOTCHAS.md` #83, #113, #115 and #116: copier, contract and add-on pitfalls referenced by rows below.

---

## 1. Signal generation (`StrategyExecutor.generate_signal`, `executor.py:5633`)

| ID | Control | Function (file:line) | Trigger | Effect | Class | Rationale | Faithful bypass | Test owner |
|---|---|---|---|---|---|---|---|---|
| SG-01 | Flat-position gate | `generate_signal` executor.py:5648 | `current_position != 0` | No signal | a | The backtest only enters when flat | No | GAP |
| SG-02 | Pending-order gate | `generate_signal` :5654 | Seat has an entry in `_pending_orders` | No signal | c | Previous entry outcome is unresolved | No | GAP |
| SG-03 | Warmup simulated-position suppression | `generate_signal` :5663-5702; `_warmup_position_state` :26527 | Replayed signals imply an open simulated position after a restart | No signal until the simulated TP/SL is hit or the session ends | a | Reproduces the position the backtest would hold | No | `test_578_resample_partial_bucket.py` (partial) |
| SG-04 | Feed not ready, module missing, or under 50 bars | `generate_signal` :5705, :5709, :5737, :5789 | No module, `md_feed.is_ready` is false, or too few bars | No signal | c | Not enough input to evaluate | No | `test_ensure_strategy_subscriptions.py` |
| SG-05 | Empty higher-timeframe frame | `generate_signal` :5769-5778 | A required HTF frame resamples to empty | Evaluation skipped | c | Would otherwise trade without its trend filter | No | GAP |
| SG-06 | Partial trailing bucket drop | `_drop_incomplete_trailing_bucket` :635 | Last resampled bucket is incomplete | That bar is excluded | a | The backtest only sees completed bars | No | `test_578_resample_partial_bucket.py` |
| SG-07 | Resample coverage rejection | `_resample_live_bars_with_coverage` :724 | Known feed-gap bars, or selection-ineligible rows | Rows filtered, or the frame is rejected | c | Feed gap | No | GAP |
| SG-08 | Unchanged-input skip | `_completed_input_unchanged` :685 (used :5797) | Evaluation index is not newer than the watermark | No re-evaluation | a | Same input gives the same output | No | `test_1695_completed_bar_watermark.py` |
| SG-09 | Strategy exception | `generate_signal` :5825-5831 | `generate_signals` raises | No signal | c | Code or data fault | No | GAP |
| SG-10 | No-new-bars watermark | `generate_signal` :5903-5906 | `unseen_count == 0` | No signal | c | Prevents phantom signals from revised old bars (#270) | No | `test_586_late_bucket_skip.py` |
| SG-11 | 30-minute bar-age ceiling | `generate_signal` :5917, :6008-6065 | Bar close is more than 30 minutes old | Older signals dropped | c | Late bar after a halt or downtime | No | `test_586_late_bucket_skip.py` |
| SG-12 | Signal-bar dedup | `generate_signal` :6073-6093; armed in `execute_signal` :6306 | Bar time equals `_last_entry_bar_time` | Bar skipped | a | One trade per signal bar, as in the backtest. Since #2181 F4, in faithful mode an allowlisted transient dispatch refusal that provably sent nothing restores the prior mark (`signal_bar_dedup_rearmed`), so the next bar's lookback can catch the signal up one bar late (see finding F4) | No | `test_511_faithful_entry_gates.py`, `test_2181_f4_dedup_rearm.py`, `parity/test_2181_f4_transient_refusal_rearm.py` |
| SG-13 | Chased-price reject (#837) | `generate_signal` :6106-6168; `_stale_signal_move_tolerance_ticks` :1341 | Price has moved in the signal's favour by more than min(0.5·SL, TP/2) ticks | Signal dropped | c | A late fill is no longer the modeled trade. `k=0` disables it (see finding F7) | No | `test_837_stale_signal_move_gate.py` |
| SG-14 | Stale-tick entry gate | `_stale_tick_entry_block` :5419 (called :28197); `stale_tick_detector.is_sustained_freeze` :381 | Persisted suspect contract, with root in GC/MGC or a sustained freeze of at least 900 s | Signal discarded | c | Frozen NT feed would book fills at a stale price (#904/#1437/#2140) | No | `test_stale_tick_gate_scope.py` |
| SG-15 | Stale-tick suspect producer | `_check_stale_ticks_impl` :12910; `detect_stale_ticks` stale_tick_detector.py:463 | NT tick older than 60 s while IBKR is fresh | Publishes the suspect set used by SG-14 | c | Frozen feed | No | `test_stale_tick_detector.py` |

## 2. Run-loop entry gates (`StrategyExecutor.run`, `executor.py:27494`)

| ID | Control | Function (file:line) | Trigger | Effect | Class | Rationale | Faithful bypass | Test owner |
|---|---|---|---|---|---|---|---|---|
| RL-01 | Session entry window | `run` :27857-27911; `SessionConfig.is_active` session.py:310 | Outside the configured days or hours | Entry skipped | a | Strategy session parameter | No | `test_823_session_boundary_bar.py` |
| RL-02 | No-new-entries cutoff (5 min) | `SessionConfig.can_enter` session.py:392-402 | Last `no_new_entries_minutes` (5) of a windowed session | Entry skipped | **d** | No equivalent found in the backtest session masks (finding F1) | No | `test_cme_halt_suppression.py` |
| RL-03 | CME halt buffer | `SessionConfig.can_enter` :376 → `in_cme_maintenance_halt` session.py:566 | 16:55-18:05 ET | Entry skipped | b / **d** | The halt itself is (b). The live buffer is 16:55-18:05, but the backtest blocks only 16:59-17:59 (`vectorized.session_masks`), so the extra minutes on each side are (d) (finding F2) | No | `test_cme_halt_suppression.py` |
| RL-04 | Grain product cutoff | `grain_can_enter` session.py:289 | Grain product within 5 minutes of a segment close | Entry skipped, including deferred entries | b | Product hours | No | `test_grain_session_safety.py` |
| RL-05 | Orphan-quarantine gate | `run` :27928-27932 | `orphan_quarantined_at` is set | Entry skipped | c | Unresolved broker state | No | `test_executor_canary_lease_reconcile.py` |
| RL-06 | Eval pending account gate | `_set_eval_pending_gate` :17340; gate :27916-27922; hydration `_hydrate_eval_settlement_tasks_on_startup` :17561 | A protective eval take is in flight on the sim account | Blocks every seat on the account and drops their pending next-bar entries | d† | Sanctioned stop 1 (graduation) | No | `test_516_eval_profit_target_take.py` |
| RL-07 | DLL latch gate | `run` :28097; `_daily_loss_latch_blocks_entry` :15664 | DLL tripped earlier today | Entries blocked for the trade date | d† | Sanctioned stop 2 | No | `test_2143_dll_latch.py` |
| RL-08 | DLL latch unknown (fleet) | `_set_daily_loss_latch` :15445; `_hydrate_daily_loss_latches` :16028 | Latch write or hydration query fails | All new entries blocked fleet-wide | c | DB fault while serving a sanctioned stop | No | `test_2143_dll_latch.py` |
| RL-09 | DLL stale-mark gate (#2151) | `run` :28103; `_dll_mark_stale_blocks_entry` :15711; `_dll_seat_has_limit` :358 | DLL seat whose IBKR bar is older than 300 s while the market is open; errors also block | Entries blocked until a fresh bar | c | Stale data, but scoped only to DLL seats (finding F5) | No (only `ralph_dll_mark_stale_entry_block_enabled`, default true) | `test_2151_dll_mark_staleness.py` |
| RL-10 | `risk.can_trade`: operator disable | risk.py:225; `disable_strategy` :811 | Strategy id is in `_disabled_strategies` | Entry blocked | d† | Sanctioned stop 3 | No | `test_2022_activation_policy.py` |
| RL-11 | `risk.can_trade`: per-seat DLL | risk.py:270-276; executor `run` :28129-28134 | `daily_pnl + unrealized <= -daily_loss_limit` | Entry blocked and day latch set | d† | Sanctioned stop 2. NULL or ≤0 disables it | No | `test_2022_activation_policy.py`, `test_2143_dll_latch.py` |
| RL-12 | `risk.can_trade`: max_positions | risk.py:278 | `abs(pos) >= max_positions` | Entry blocked | a | One-position model; #2022 calls it strategy mechanics | No | `test_2022_activation_policy.py` |
| RL-13 | Failure pause | `run` :28145-28153; set in `_send_order_now` :7484-7494, :20583-20592, :23930-23937 | 3 consecutive broker rejects or failures | Entries blocked for 30 minutes plus 60 s | c / **d** | The trigger is a broker fault, but the fixed 30-minute duration is discretionary (finding F3) | No (docstring :5576-5580) | `test_2113_native_rejection_finality.py`, `test_2134_native_rejection_release_sweep.py` |
| RL-14 | Cooldown (1 bar) | `_live_only_entry_block` :5586-5592 | Less than one base-timeframe bar since the last signal | Entry blocked | d | Not in the backtest | **Yes** (:5582) | `test_511_faithful_entry_gates.py` |
| RL-15 | Max entries per day (10) | `_live_only_entry_block` :5595; `_coerce_max_entries_per_day` :512 | `entries_today >= cap` | Entry blocked | d | Churn cap | **Yes** | `test_511_faithful_entry_gates.py` |
| RL-16 | 30-minute close window | `_live_only_entry_block` :5600-5606 | Flat and 0 < minutes to close ≤ 30 | Entry blocked | d | Not in the backtest | **Yes** | `test_511_faithful_entry_gates.py` |
| RL-17 | Hot reload seat lifecycle | `run` :27697 (`_maybe_reload_strategies`); `_reload_strategies` :4680-4693 | DB enable, disable or retire | Seat added or removed; orphaned in-flight orders are kept for fill resolution | d† | Sanctioned stop 3 (operator) | No | `test_follower_revalidation_on_reload.py` |
| RL-18 | Authorization / eligibility load filter | `load_strategies` :3301, :3903; SQL `live_strategy_entry_eligible` | Live-role seat not eligible | Seat not loaded | b | #1943 deployment precondition; fails closed | No | `test_1943_executor_authorization.py` |
| RL-19 | Main-loop exception isolation | `run` :28399-28401 | Any error in a tick | Rest of that tick aborted | c | Fault isolation | No | `test_executor_loop_timing.py` |

## 3. Dispatch (`execute_signal` :6276, `_send_order_now` :6867)

| ID | Control | Function (file:line) | Trigger | Effect | Class | Rationale | Faithful bypass | Test owner |
|---|---|---|---|---|---|---|---|---|
| DS-01 | Next-bar-open supersede | `_register_pending_next_bar_entry` :6325 (:6397) | New signal while one is pending | Older pending entry replaced | a | The newer bar wins | No | `test_entry_timing_ab.py` |
| DS-02 | Next-bar eval-settlement drop | `_process_pending_next_bar_entries` :6449-6457 | Sim account is in `_eval_pending_sim_accounts` | Pending entry dropped | d† | Sanctioned stop 1 | No | `test_2022_activation_policy.py` |
| DS-03 | Next-bar timeout drop | `_process_pending_next_bar_entries` :6461-6469 | No next bar within 1.5× the base timeframe | Dropped, with no fallback | c | Feed did not print. Dormant: no seat uses `next_bar_open` | No | `test_entry_timing_ab.py` |
| DS-04 | DLL latch at dispatch | `_send_order_now` :6891 | Latched today | Dispatch refused | d† | Sanctioned stop 2 | No | `test_2143_dll_latch.py` |
| DS-05 | DLL stale mark at dispatch | `_send_order_now` :6895 | As RL-09 | Dispatch refused | c | As RL-09 (finding F5) | No | `test_2151_dll_mark_staleness.py` |
| DS-06 | Unrealized DLL breach at dispatch | `_send_order_now` :6897-6911; `_unrealized_dll_breached` :287 | daily + unrealized ≤ −DLL | Refused and latch set | d† | Sanctioned stop 2 | No | `test_2142_dll_price_basis.py` |
| DS-07 | CME halt at dispatch | `_send_order_now` :6929; `_in_cme_maintenance_halt` :6534 | Inside the halt buffer | Entry suppressed | b / d | Same buffer as RL-03 (finding F2) | No | `test_cme_halt_executor_gate.py` |
| DS-08 | Grain hours at dispatch | `_send_order_now` :6941 | `grain_can_enter` is false | Entry suppressed | b | Product hours | No | `test_cme_halt_executor_gate.py` |
| DS-09 | Zero quantity | `_send_order_now` :6986 | Resolved quantity ≤ 0 | Skipped | c | Config fault | No | `test_1653_audit_outcome_evidence.py` |
| DS-10 | Fractional size to mini contract | `load_strategies` :3519-3546; `config.MINI_INSTRUMENT_MAP` | `contract_size < 1` and the instrument has a mini | Instrument switched; quantity = round(size × 10). If that rounds to 0 the seat is **not loaded** (`invalid_mini_quantity`, :3545) | b | Fractional contracts do not exist | No | GAP |
| DS-11 | SL-overlap bracket strip | `_send_order_now` :7042-7072, :7127 | Signal bar already traded through the SL (signal_close mode on CrossTrade) | Entry sent without TP/SL, then flattened on fill (FL-03) | b | NT rejects stops through the market; the flatten stands in for the backtest SL loss. The overlap is measured on the signal bar and has no backtest counterpart (#2177) | **Yes** (`_sl_overlap_strips_bracket`): bracket kept and held; a stop-through-market reject goes to FL-01 | `test_1854_sl_overlap_flatten.py`, `test_executor_sl_bar_overlap_fidelity.py`, `test_2177_sl_overlap_faithful.py`, `parity/test_sl_overlap_faithful_2177.py` |
| DS-12 | Firm news lockout | `_send_order_now` :7081-7106; `_check_firm_news_lockout` :7735 | A news-enforced follower firm is in its window; fails closed on calendar error | Entry suppressed | b | Firm rule | No | `test_live_executor_news_gate.py` |
| DS-13 | Authorization snapshot recheck | `_entry_eligibility_snapshot` :3737; :7167-7186, :7265-7286, :7356-7375 | Not eligible, fingerprint or revision changed, or DB error | Entry refused | b | #1943 contract; fails closed | No | `test_1943_executor_authorization.py` |
| DS-14 | Dispatcher lease | `_send_order_now` :7200-7206; `_register_dispatcher` :18190 | Lease stale or not registered | Entry blocked | c | Prevents two processes dispatching the same entry | No | `test_2134_dispatch_reservations.py` |
| DS-15 | Unconfirmed-entry quarantine claim | `_send_order_now` :7210-7232; `_quarantine_unconfirmed_entry` :18072 | Pre-send claim fails, or the outcome is unknown after the send | Entry blocked, or seat quarantined until a fill resolves it | c | Unresolved order state | No | `test_2134_dispatch_reservations.py` (unpersisted-gate branch is a GAP); replay: `parity/test_broker_adverse_1901.py` (late ack, never-acked, restart) |
| DS-16 | Dispatch reservation | `_send_order_now` :7294-7329; `_reserve_entry_dispatch` :18273 | Reservation write fails or is refused | Entry blocked, quarantine unwound | c | A durable send record is required | No | `test_2134_dispatch_reservations.py` |
| DS-17 | Transient quote retry | `_send_order_now` :7381-7463; `_transient_retry_price_guard_ok` :1277 | First reject is "failed to quote instrument" | One retry after 1 s; refused if older than 5 s or moved more than SL/2 | c | Pre-placement broker reject | No | `test_1307_transient_quote_retry.py` |
| DS-18 | Synchronous reject release | `_send_order_now` :7471 | Broker returns Rejected | Quarantine cleared, failure strike counted | c | Terminal broker reject | No | `test_2113_native_rejection_finality.py` |
| DS-19 | Stop-through-market emergency flatten | `_send_order_now` :7522-7535; `_is_stop_through_market_error` :1235 | Synchronous SL-leg reject | Async flatten (FL-01) | c | Naked position | No | `test_658_sl_reject_flatten.py` |
| DS-20 | Webhook timeout treated as unknown | `_send_order_now` :7566-7581; `CrossTradeClient.send_webhook` client.py:201-270 | 15 s timeout | Never resent; pending kept; seat quarantined | c | Avoids double fills (#1379) | No | `test_1379_webhook_timeout_unknown.py` |
| DS-21 | Untracked-order quarantine | `_send_order_now` :7714-7723 | Webhook OK but no `live_orders` row | Seat quarantined | c | Orphan risk | No | GAP |
| DS-22 | Entry concurrency cap and jitter | `send_webhook` client.py:272-286 | Entry burst | At most 8 in flight, 0-150 ms jitter | c | #1379 timeouts on bursts | No | `test_1379_webhook_timeout_unknown.py` |
| DS-23 | Order-format resolution | `_resolve_crosstrade_order_format` :19943; `_crosstrade_limit_eligible` :19924 (checked at send :7233-7237 and route :20002); `CrossTradeTrader.place_limit_bracket` trading.py:326 | Seat is in `ralph_crosstrade_limit_format_seats` (wins), else global `ralph_crosstrade_order_format == "limit"` | Marketable-limit entry priced `ralph_crosstrade_limit_buffer_ticks` (default 4) through the reference and tick-aligned; it may not fill. **Downgraded to atomic** when (1) the seat has any `follower_accounts`, i.e. funded copy followers (:19971-19977, `crosstrade_limit_downgraded_funded_followers`, so a money-path seat never uses limit); (2) the order is not limit-eligible (TP and SL > 0, positive entry price and tick size); (3) settings cannot be read or parsed (:19979-19984) | d | A/B experiment, structurally sim-only. Inert in production: the default is atomic and the seat list is empty (finding F6) | No | `test_crosstrade_order_format.py` |
| DS-24 | Bracket and order-type mapping | `StrategyExecutor._execute_crosstrade` :19986-20036; `CrossTradeTrader.place_bracket` trading.py:241; `place_order` :387; `_build_signal` :230 | Every entry | TP > 0 and SL > 0: atomic market bracket (`place_bracket`, `tif=day`, TP/SL in ticks) or the DS-23 limit bracket. **Otherwise a plain MARKET order with no TP/SL** (`place_order`, :20029-20036). That path is also taken when DS-11 strips the legs. An error body becomes Rejected | b | Broker protocol; the unbracketed path relies on FL-03 or the strategy exit | No | `test_crosstrade_order_format.py` |
| DS-25 | REST retry and rate limit | `CrossTradeClient._request` client.py:98-181; `_rate_limit` :76 | 5xx, connection error or 429; more than 60 requests/min | Up to 3 tries with backoff; throttled | b | API limits. Reads only, never order sends | No | `test_crosstrade_get_executions_strict.py` (5xx/429 branches and rate limit are a GAP) |
| DS-26 | Tradovate missing contract | `_execute_tradovate` :20044 | `contract_id` is None | Synthetic Rejected | c | Config fault (fallback broker) | No | GAP |
| DS-27 | Front-month roll | `_get_front_month_mmyy` trading.py:84; `_instrument_for_nt` :162 | Calendar | Chooses the contract: index futures roll Tuesday of expiry week; physicals roll before delivery; October gold is excluded | b | Exchange and firm liquidation-only months | No | `test_crosstrade_front_month.py` |
| DS-28 | Contract preflight probe | `scripts/contract_preflight.py::run_preflight` :566 | Pre-open timer (12:45 UTC) | Probe order on `SimRalph-Test` plus an alert. Does not gate executor entries | c | #1455, gotcha #115 | n/a (offline) | `test_contract_preflight.py` |
| DS-29 | Copier coverage pre-deploy gate | `scripts/copier_coverage_reconcile.py::_gate_evaluation` :1014; `scripts/copier_coverage_reconcile.py::main` :1160-1195 | `--check-seat` with no tab, follower off, or firm disallows the instrument | Exit 1 blocks enabling the seat | b | Copier topology and firm policy (#1380, gotcha #113) | n/a (offline) | `test_copier_coverage_reconcile.py` |

## 4. Exits, flattens and recovery

| ID | Control | Function (file:line) | Trigger | Effect | Class | Rationale | Faithful bypass | Test owner |
|---|---|---|---|---|---|---|---|---|
| FL-01 | SL-reject emergency flatten | `_sl_reject_emergency_flatten` :8070; `_watch_async_sl_reject` :8961 | Protective stop rejected, synchronously or within 30 s | Flatten, tagged `sl_reject` | c | Naked position | No | `test_658_sl_reject_flatten.py`, `test_1854_sl_overlap_flatten.py` |
| FL-02 | SL-reject refusal or failure | same, :8106-8139 | Refused before send, unverified, or error | Report, or quarantine with recovery suppressed | c | Unresolved order state | No | `test_1854_sl_overlap_flatten.py` (pre-send refusal is a GAP) |
| FL-03 | SL-overlap market flatten | `_sl_overlap_flatten_after_fill` :8251 (send :8696) | DS-11 entry fills | Closed at market right away, tagged `sl_overlap_flatten` | a / c | Non-faithful only; it closes trades the backtest holds (#2177) | **Yes** (never armed in faithful mode) | `test_1854_sl_overlap_flatten.py`, `test_2177_sl_overlap_faithful.py` |
| FL-04 | SL-overlap guards | same, :8445-8774; `_sl_overlap_strict_close_preflight` :23407 | Entry not booked, sibling seat, preflight unsafe, lag window exhausted, or ledger failure | No close, or quarantine plus page | c | Unresolved identity or broker state | No | `test_1854_sl_overlap_flatten.py` (lag path is a GAP) |
| FL-05 | Naked-bracket auto flatten | `_naked_bracket_response` :9965; `_try_save_bracket_order_ids` :21777 | Confirmed naked bracket with `ralph_auto_flatten_on_naked_bracket` (default true) | Flatten, tagged `naked_bracket`; suppressed if unconfirmed, recovery is suppressed, or a sibling seat would be closed | c | Missing protection | No | `test_575_naked_bracket_flatten.py`, `test_1337_naked_remediation.py` (cross-close branch is a GAP) |
| FL-06 | Session-close flatten | `_session_flatten_due`; `_exit_session` → `session.exit_session_for` / `firm_flatten_at` / `DailyCloseExitSession.should_flatten`; `firm_configs.FIRM_FLAT_BY_ET`; `SessionConfig.should_flatten`; `_flatten_session_strategy` / `_flatten_session_strategy_claimed` | Faithful mode (#2178): the seat window is entry-only. The forced exit is 16:59 ET for a sim seat, min(16:59, declared `flat_by_et`) for a prop-firm seat, and the legacy `session_end` flatten for a firm with no declared value. A product early close wins when earlier. Non-faithful: before the seat's `session_end` | Close sent through `_flatten_with_verify` | a / b | 16:59 ET is the backtest's only forced exit (`vectorized.session_close_mask`, holiday early closes applied). A firm close earlier than 16:59 is (b), a modeled firm constraint (finding F9). Early closes are product constraints | No | `test_2178_session_window_entry_only.py`, `tests/parity/test_session_window_entry_only_2178.py`, `test_2026_session_flatten_deadline.py` |
| FL-07 | Session-flatten guards | `_flatten_session_strategy_claimed` :14917-15142; `_strict_session_position_preflight` :14776; `_session_flatten_attempt_claimable` :14501 | Calendar unknown, market closed, exit-send cutoff, sibling seat, broker flat or ambiguous, once-per-day claim, verify failure | Suppress, retry, or quarantine | b / c | Exchange hours and unresolved state | No | `test_2106_session_flatten_burst.py`, `test_cme_halt_suppression.py` (missing-price and ledger-failure branches are a GAP) |
| FL-08 | Session-flatten dispatcher and deadline monitor | `_flatten_session_snapshot` :15187; `_session_flatten_deadline_monitor` :15245 | Due seats | Limited concurrency; never sends after the close | c | CrossTrade 429 rate limits | No | `test_2106_session_flatten_burst.py`, `test_2026_session_flatten_deadline.py` |
| FL-09 | Reconcile deferral near the close | `_reconcile_deferred_for_session_flatten` :14201; `run` :27723 | Within 2 minutes of the forced-exit close (`_exit_session`, #2178) | Reconcile pass skipped | c | Keeps the close window clear | No | `test_2026_session_flatten_deadline.py` |
| FL-10 | Post-session sweep flatten | `_post_session_sweep_due` (called from `run`); `_held_across_daily_close` → `session.held_across_daily_close` over the durable open-row snapshot (`_record_daily_close_ledger` from the offloaded, bounded `_select_open_positions`; invalidated by `_close_position`; no event-loop DB I/O); `_orphan_retry_due` | Position open outside its forced-exit session (faithful: the Globex trading day, so a hold past `session_end` is kept), or, in faithful mode, a position whose durable open row (id, opened_at, quantity) shows it survived a missed forced-exit close into the next trading day. Missing or mismatched evidence means no sweep, and the missed-close monitor pages | Flatten; on failure, quarantine with 60 s/5 m/15 m/1 h backoff | b | Catches seats the timed flatten missed | No | `test_2178_session_window_entry_only.py` (CME-closed skip: `test_cme_halt_executor_gate.py`) |
| FL-11 | Post-session fill handling | `_check_fills_crosstrade` :24323-24656 | Entry fills after the session ends (entry-window containment; stays on the entry session under #2178) | Flatten; guards for ownership, sibling seat and retries | b / c | Flat after session | No | `test_906_flatten_path_hardening.py` |
| FL-12 | Protective DLL flatten | `_run_protective_dll_flatten` :16103 (called :27797) | daily + unrealized breaches the DLL with a position open | Latch, mid-session flatten, tagged DLL | d† | Sanctioned stop 2. Not in the strategy backtest | No | `test_2143_dll_latch.py`, `test_1639_dll_latched_seat_loop.py` (unconfirmed-flatten branch is a GAP) |
| FL-13 | DLL worse-of-NT mark and ratchet | `_apply_dll_nt_worse_marks` :15902; `_apply_dll_mark_ratchet` :15952; `_update_position_prices` :22016-22227 | IBKR mark stale on a DLL seat | Unrealized P&L is only ever lowered, so FL-12 can fire sooner | d† | Input to sanctioned stop 2 | No | `test_2151_dll_mark_staleness.py` |
| FL-14 | Eval protective profit take | `_eval_profit_target_reached` :17246; `_take_eval_profit` :17651 (called :27847); `CrossTradeTrader.flatten_account` trading.py:486 | Fresh net liquidation ≥ size + target + buffer | Account flatten; quarantine on failure | d† | Sanctioned stop 1 (graduation) | No | `test_516_eval_profit_target_take.py`, `test_eval_threshold_monitor.py` |
| FL-15 | Heartbeat time exit | `_is_heartbeat_time_exit_due` :14115; `_run_heartbeat_time_exit` :16295 | `heartbeat_safety` seat held ≥ `max_hold_minutes` | Flatten | a | The canary strategy's own parameter | No | `test_heartbeat_safety.py` |
| FL-16 | Close-intent claim and release | `_claim_ambiguous_close_intent` :16460; `_release_unexecuted_close_intent` :16549; `_clear_close_intent_if_no_open_ledger` :16604; `_clear_verified_close_intent_if_no_open_ledger` :16652 | Before any CrossTrade `closeposition` | Durable one-send latch; released only with native proof | c | Unknown close outcome | No | `test_906_flatten_path_hardening.py`, `test_2026_close_intent_no_send.py` |
| FL-17 | `_flatten_with_verify` | :16732 (exit window :16777; intent :16812; single send :16853/:16876; verify :16927-17062); `flatten_position_with_status` trading.py:444 | Every flatten | Refuses outside the exit-send window. Sends exactly once (the `retries` argument is ignored). Requires a native exit fill, no working orders and two flat reads | c | Unresolved broker outcome | No | `test_906_flatten_path_hardening.py`, `test_2106_session_flatten_burst.py` (reappear, working-orders and unacknowledged paths are a GAP) |
| FL-18 | Per-tick latched-flatten skip | `_skip_latched_per_tick_flatten` :16389 | Recovery suppressed on a CrossTrade seat | Skips DLL and heartbeat flattens | c | Prevents resending an ambiguous close | No | `test_1639_dll_latched_seat_loop.py` |
| FL-19 | Cross-close guard | `_flatten_cross_close_risk` :3654 | Two or more seats share an account and base instrument | Account-wide flatten refused or deferred | b | A netted broker flatten would close a sibling seat | No | `test_906_flatten_path_hardening.py` |
| FL-20 | Orphan quarantine | `_quarantine_orphan` :18401; `_quarantine_failed_flatten` :18348; `_report_failed_flatten` :18371 | Failed flatten or reconcile orphan | Durable entry block; may suppress recovery | c | Unresolved position | No | `test_906_flatten_path_hardening.py`, `test_2026_close_intent_no_send.py` |
| FL-21 | Orphan recovery | `_run_orphan_recovery` :18568-18904; `_flatten_recovery.attempt_second_path_flatten` :620; `build_recovery_backoff` :840 | Quarantined orphan | CrossTrade: page only. Others: `cancelallorders` plus a counter order, skipped while siblings are exposed | c | #221/#831 | No | `test_flatten_recovery.py` |
| FL-22 | Global-cancel side effects | `_reverify_fleet_brackets_after_global_cancel` :19161; `_clear_recovered_seat_leftover_legs` :19279; `CrossTradeTrader.cancel_all_orders` trading.py:616 | A global cancel was sent | Re-verifies sibling brackets; naked siblings go to FL-05 | c | The cancel is account-global | No | `test_flatten_recovery.py` |
| FL-23 | Startup recovery hydration | `_hydrate_recovery_tasks_on_startup` :17940 | Quarantined seat with an open position after restart | Orphan recovery restarted | c | Restart recovery | No | `test_flatten_recovery.py` |
| FL-24 | Native-rejection sweep and release | `_sweep_native_rejected_quarantines` :23998; `_release_native_rejected_entry` :23697 | NT rejected the entry natively | Quarantine released, failure strike counted | c | Broker reject | No | `test_2134_native_rejection_release_sweep.py`, `test_2113_native_rejection_finality.py` |
| FL-25 | Pending entry 60 s timeout | `_check_fills_crosstrade` :24818-24950 | More than 60 s with no position | Entry-only recovery, native release, or quarantine | c | Unresolved webhook | No | `test_2113_native_rejection_finality.py` |
| FL-26 | Entry booking preflight | `_preflight_ct_entry_booking` :23120 | Source identity or receipt is not exact | Order stays pending, not booked | c | Prevents mis-booking | No | `test_entry_fill_validation.py` (unresolved fill-time branch is a GAP) |
| FL-27 | Broker-flat requires a native exit | `_defer_flat_confirmation_when_market_closed` :6593; `_check_fills_crosstrade` :24990-25030 | Broker reports flat without an exact native exit fill | Ledger kept open; flat gate SG-01 keeps blocking | c | Partial snapshot or orphan | No | `test_906_flatten_path_hardening.py`, `test_832_degraded_positions_fail_closed.py` |
| FL-28 | Reconcile actions | `_reconcile_positions` :26935-27261 | Ambiguous rows, canary lease, DB open but broker flat, broker orphan, quantity mismatch | Preserve, defer, book close, quarantine, or overwrite quantity with NT's | c | Phantom or orphan state | No | `test_executor_reconcile_durable_close.py`, `test_executor_canary_lease_reconcile.py`; replay: `parity/test_broker_adverse_1901.py` (orphan refusal + quarantine, suppressed-quarantine page). The quantity overwrite branch never adopts an opposite-sign or larger broker position (#2186): it quarantines with recovery suppressed and pages (`test_2186_oco_reversal_containment.py`; replay D8 in `parity/test_broker_adverse_1901.py`) |
| FL-29 | Bracket exit-price inference | `_compute_bracket_exit_price` :25874 | Bracket exit booked | Exit priced at the TP/SL tick level, not the IBKR close | a | P&L reconstruction | No | `test_executor_realized_exit_frame.py` |
| FL-30 | Shutdown | `_graceful_shutdown` :27315; `StrategyExecutor.stop` :29044; watchdog `_heartbeat_loop` :28904 | SIGTERM/SIGINT, or a stalled loop | Tasks cancelled. No flatten; broker brackets stay in place | c | Restart safety | No | `test_watchdog_exit_code.py`, `test_heartbeat_recovery_decouple.py` |
| FL-31 | Daily reset | `_reset_daily_state` :20074; startup P&L reset `load_strategies` :3318-3374 | ET date rollover, or a restart | Resets cap and dedup, clears the DLL latch; startup reconciles `daily_pnl` | a / d† | Day boundary; feeds sanctioned stop 2 | No | `test_2143_dll_latch.py` (startup reconcile is a GAP) |
| FL-32 | Tradovate fills and pending resolution | `_check_fills` :20465-20488; `_process_order_updates` :20493 | netPos 0, or ExecutionFailed | Close booked, or pending dropped | a / c | Fallback broker | No | GAP |

## 5. Copier and follower paths

| ID | Control | Function (file:line) | Trigger | Effect | Class | Rationale | Faithful bypass | Test owner |
|---|---|---|---|---|---|---|---|---|
| CP-01 | Follower divergence detection | `_check_follower_divergence` :10707; `_check_and_track_follower_divergences` :22728 | Follower position ≠ master on two reads 3 s apart | Divergence recorded | c | Copier mismatch | No | `test_1475_follower_autoflatten_settle_gate.py`, `test_1432_copy_leg_halt.py` |
| CP-02 | Follower auto-flatten | `_handle_follower_divergences` :10854; `_settle_reconfirm_and_flatten_follower` :11027 | Naked follower with `ralph_auto_flatten_follower_divergence` (default **false**) | Ends at CP-03 | c | Copier mismatch | No | `test_1414_follower_divergence_action_taken.py` |
| CP-03 | Follower close never sent | `_flatten_follower_once_with_durable_latch` :11010 (:11022) | Any follower flatten request | Always returns `follower_close_deferred_native_proof_unavailable` and sends nothing | obs | No follower-scoped native fill proof. #1617 owns copier recovery | No | `test_1379_webhook_timeout_unknown.py` |
| CP-04 | Copy-aware reconcile after a master flatten | `_reconcile_followers_after_master_flatten` :11150 | Master emergency-flattened, follower still open | Keeps the OCO if the market is closed; otherwise goes to CP-03 | c | Orphaned follower | No | `test_1379_webhook_timeout_unknown.py` |
| CP-05 | Copy-episode halts | `_copy_episode_entry_permitted` :2389; `_copy_episode_halts_enabled` :2385; `copy_episode.CopyEpisodeTracker._arm_halt` :725 | Follower missed, or exited early or late | Evidence only. `halt_enabled` is hard-coded false | obs | Policy retired by #2023 | n/a | `test_1659_copy_episode.py`, `test_1663_rollout.py` |
| CP-06 | Copied-entry reject route halt | `_watch_async_copy_entry_reject` :9067; `copy_episode.arm_rejected_entry_halt` :267 | NT rejected a follower's copied entry | Durable record only (`entry_policy=observation_only`) | obs | Nothing consumes it | No | `test_1659_executor_integration.py` |
| CP-07 | Hourly copier reconcile | `copier_coverage_reconcile.py::evaluate` :670 | Wrong tab contract, follower off, armed orphan tab | Page only | c | #1380/#2099 | n/a | `test_copier_coverage_reconcile.py` |

## 6. Observe-only, inert or dormant (not gates)

| ID | Control | Location | Status |
|---|---|---|---|
| OB-01 | Canonical feed gate | `canonical_feed_gate.evaluate_canonical_feed_gate` :174; `StrategyExecutor._canonical_feed_entry_allowed` :4989 | Computes the verdict and sends alerts. **No entry path calls it** (observational since #1629). Tests: `test_canonical_feed_gate.py`, `test_canonical_feed_gate_executor.py` |
| OB-02 | Apex intraday floor / dispatch buffer | `_intraday_apex_entry_state` :4163; `_report_intraday_apex_telemetry` | Telemetry only since #2022 (`test_1999_intraday_apex_equity.py`) |
| OB-03 | Fleet position and loss limits; max-drawdown; firm-floor 2× cushion; firm-floor snapshot breaker | `risk._observe_global_limits` :377; `_observe_real_balance` :428-638; `can_trade` :256-268 | Log or alert only. The breaker defaults off (`test_2022_activation_policy.py`, `test_real_balance_gate.py`, `test_firm_floor_snapshot_breaker.py`) |
| OB-04 | Stale-fill and basis-drift detectors | `_is_stale_fill_roundtrip` :1827; `_basis_drift_boundary_risk` :1149 | Alert only (`test_stale_fill_detector.py`, `test_basis_drift_boundary_guard.py`) |
| OB-05 | NT add-ons and webhook | `services/nt-webhook/*.cs`, `server.py`, `reconciler.py`, `finality.py` | No order submit, cancel or flatten. The IBKR feed self-heal (`RalphTickHeartbeatExporter.cs::EvaluateIdleFeedSelfHeal` :1340) reconnects data only, at most twice a day. Load shedding and dedup protect telemetry, and finality feeds quarantine release (DS-15, FL-24) |

## Inventory counts

Counts cover 102 rows across sections 1-5. Section 6 lists 5 observe-only groups that are not gates and are not counted.

A row with a split class is counted under the class **further from the backtest**: a/c counts as c, a/b as b, b/c as c, b/d and c/d as d, and a/d† as d†.

| Class | Rows | IDs |
|---|---|---|
| a: frozen strategy | 10 | SG-01, SG-03, SG-06, SG-08, SG-12, RL-01, RL-12, DS-01, FL-15, FL-29 |
| b: product/broker constraint | 14 | RL-04, RL-18, DS-08, DS-10, DS-11, DS-12, DS-13, DS-24, DS-25, DS-27, DS-29, FL-06, FL-10, FL-19 |
| c: technical fault | 55 | every other SG, RL, DS, FL and CP row |
| d: discretionary, unsanctioned | 8 | RL-02, RL-03, RL-13, RL-14, RL-15, RL-16, DS-07, DS-23 |
| d†: owner-sanctioned stop | 12 | RL-06, RL-07, RL-10, RL-11, RL-17, DS-02, DS-04, DS-06, FL-12, FL-13, FL-14, FL-31 |
| obs (in sections 1-5) | 3 | CP-03, CP-05, CP-06 |

Of the 8 unsanctioned (d) rows, 3 (RL-14, RL-15, RL-16) are bypassed in faithful mode. The other 5 (RL-02, RL-03, DS-07, RL-13, DS-23) are active in faithful mode and appear as findings F1, F2, F3 and F6.

## Findings

These are routed, not fixed. "Active in faithful mode" means the control fires on production, where `RALPH_LIVE_BACKTEST_FAITHFUL=true`.

### Unsanctioned discretionary or borderline controls active in faithful mode

| # | Control | Evidence | Why it matters |
|---|---|---|---|
| F1 | RL-02: no-new-entries cutoff in the last 5 minutes of a windowed session | `session.py:392-402` (`SessionConfig.can_enter`, `no_new_entries_minutes=5`). No reference outside `session.py`, and `vectorized.session_masks` has no entry cutoff before the session end | A valid signal in the last 5 minutes of a windowed session is suppressed live but traded in the backtest. Overnight and wrap sessions (start > end) are unaffected |
| F2 | RL-03 / DS-07: CME halt buffer | Live 16:55-18:05 ET (`in_cme_maintenance_halt` session.py:566). Backtest 16:59-17:59 ET (`vectorized.session_masks` docstring) | 4 minutes on each side where the backtest admits entries and live does not. Small, but deterministic and unmodeled |
| F3 | RL-13: failure-pause duration | 3 rejects pause entries for 30 minutes plus 60 s (`_send_order_now` :7484-7494, :23930-23937). The docstring at :5576-5580 deliberately keeps it on in faithful mode | The trigger is a technical fault (c), but the fixed 30-minute duration is a discretionary cooldown. A signal arriving after the broker recovers is still suppressed |
| F4 | SG-12: dedup armed before dispatch refusals | `execute_signal` :6306 records `_last_entry_bar_time` before `_send_order_now` runs DS-04 to DS-16 | When dispatch is refused for a transient reason, that signal bar is consumed and never retried. The refusal then reads as a missed trade with no further attempt. Class (c); flagged because it turns a transient refusal into a permanent miss. **Fixed 2026-10-10 (#2181 F4), faithful mode only:** `_send_order_now` returns a `_TransientEntryRefusal` from an explicit allowlist: stale DLL mark at dispatch, stale dispatcher lease, unpersisted quarantine gate, failed or refused dispatch reservation, and authorization-revision churn. It does so only when no webhook went out in the call and any quarantine the call claimed was confirmed unwound. `execute_signal` then restores the prior `_last_entry_bar_time`. The next bar rescans the signal bar, still subject to #837, the 30-minute max age and the session gates. Everything else keeps the mark: terminal refusals (DLL latch or limit, CME halt, grain hours, zero quantity, news lockout, authorization not eligible), broker rejection, unknown outcome, any exception, and any refusal after a send started. Faithful OFF is unchanged. The `next_bar_open` path is not changed. In the differential replay a caught-up entry shows as `MISSING_LIVE` at the backtest bar plus `EXTRA_LIVE` one bar later on the same signal bar. Owners: `test_2181_f4_dedup_rearm.py`, `parity/test_2181_f4_transient_refusal_rearm.py` |
| F5 | RL-09 / DS-05: #2151 DLL stale-mark entry block | `_dll_mark_stale_blocks_entry` :15711 applies only when `_dll_seat_has_limit` (:358). Production has 8 of 64 enabled live seats with a finite DLL of 500-2500 (read-only query, 2026-10-09) | The same stale-mark condition blocks entries on DLL seats and not on others. That is technical containment in service of sanctioned stop 2. Correctly (c), but it is a live-only suppression path that the differential replay should model as a technical fault, not a strategy no-trade |
| F6 | DS-23: marketable-limit A/B entry | `_resolve_crosstrade_order_format` :19943; `place_limit_bracket` trading.py:326 | Inert today: no production `.env` override, so the format is atomic and the seat list is empty. Seats with funded followers are always downgraded to atomic (:19971-19977), so only a follower-less sim seat can be affected. If such a seat is listed, its entries can go unfilled where the backtest assumed a fill. No faithful check |
| F7 | SG-13: chased-price reject (#837), `k=0.5` | `generate_signal` :6106-6168 | Classified (c) because the signal is late. In faithful mode it still drops entries the backtest takes at next-bar open whenever price has run more than min(0.5·SL, TP/2). Needs a calibration source under #1901 item 5 |

### Owner-sanctioned stops active in faithful mode (documented, no action)

**Per-seat DLL family** (RL-07, RL-08, RL-11, DS-04, DS-06, FL-12, FL-13, FL-31):

- This is #2022 stop 2.
- Production currently has **8 enabled live seats with a finite DLL** (minimum 500, maximum 2500); bench seats have none.
- These paths are therefore live, not dormant. The differential replay must expect DLL exits on those seats and must not count them as strategy exits.
- Billion-dollar or disabled limits remain intentional. Nothing here recommends re-arming them.

**Graduation or payout** (RL-06, DS-02, FL-14):

- This is #2022 stop 1.
- It is account-scoped: one eval take pauses every seat on that sim account.

**Operator disable and hot reload** (RL-10, RL-17):

- This is #2022 stop 3.
- The `clear_orphan.py::flatten_unmatched` (:229) operator CLI is the manual equivalent.

### Modeled firm constraints in faithful mode (#2178)

- **F9 (class b): per-firm flat-by deadline.** In faithful mode a seat's session window is entry-only and positions are held to the backtest's 16:59 ET close, except where the seat's prop firm (from non-terminal `prop_farm_accounts` rows on the seat's sim account) requires flat earlier.
  - `firm_configs.FIRM_FLAT_BY_ET` declares, with sources and dates: apex 16:59, bulenox 16:59, tradeify 16:44, goat 16:54, lucid 16:44.
  - The remaining live-vs-backtest divergence is a few minutes before 16:59 for Tradeify, Goat and Lucid seats.
  - Firms without a declared value (mffu, blusky, tradeday, blueguardian) keep the legacy `session_end` flatten, logged once per seat.
  - Fail closed: firms resolve from every non-terminal prop row (`LiveStrategy.prop_firms`, same predicate as `has_real_prop_account`, no `account_name` filter). A prop seat with no resolvable firm, a NULL firm, or an undeclared firm keeps the legacy flatten. Only a seat with no prop account at all holds to 16:59.
  - FL-08 companion: while the next trading day is active, the deadline monitor pages (`daily_close_unverified`, deduped per forced-exit close) a held faithful seat whose durable ledger row proves it crossed the close, or whose ledger evidence stays unknown for 60 s (`_daily_close_unverified_hold`).
  - **Follow-up:** the selection backtest does not model per-firm closes; a firm-aware forced exit in `vectorized.session_close_mask` would remove F9.

### Non-discretionary observations

- **CP-03:** no follower close is ever sent. All follower flatten requests defer, which is intentional pending #1617.
- **CP-06:** the copied-entry reject halt is recorded but never consumed.
- **OB-01:** the canonical feed gate is not wired into any entry path.
- **FL-17:** the `retries` argument to `_flatten_with_verify` is ignored by design (one send only). Callers passing `retries=1` should not assume a retry.

## Frozen execution contract fields

The contract that pins what was selected for a seat is assembled from these existing sources. A separate #1901 workstream adds persistence (a new migration plus `engine/src/live/execution_contract.py`); this section maps fields only.

| Contract field (issue #1901 item 1) | Current source | Matrix rows that consume it |
|---|---|---|
| Winner/run and strategy source identity | `live_strategy_configuration_snapshot` → `winner` {id, name, strategy_type_id, instrument_id}; `live_strategy_configuration_fingerprint` (#1943, `scripts/migrate_2026-09-16_1943_assignment_authorization.sql:159`, :233) | RL-18, DS-13 |
| Parameters (SL/TP ticks, timeframe, strategy-native limits) | snapshot `winner.parameters` | SG-*, DS-11, FL-03, FL-29 |
| Instrument/contract mapping and roll | snapshot `instrument_id`; `_instrument_for_nt` / `_get_front_month_mmyy`; `MINI_INSTRUMENT_MAP` | DS-10, DS-27, DS-28 |
| Sizing policy and resolved quantity | snapshot `assignment.contract_size`; `live_quantity` from `load_strategies` | DS-09, DS-10 |
| Position and re-entry behavior | snapshot `assignment.max_positions`; flat gate | SG-01, RL-12 |
| Session, timezone and calendar | snapshot `assignment.session_start` / `session_end` / `trading_days`; `session.py` | RL-01 to RL-04, FL-06 |
| Entry timing and order type | snapshot `assignment.entry_timing_mode`; order format (DS-23) | DS-01 to DS-03, DS-23, DS-24 |
| Lifecycle stops (sanctioned) | snapshot `assignment.daily_loss_limit` / `max_drawdown`; prop account `status` / firm | RL-06 to RL-11, FL-12 to FL-14 |
| Cost/fill model | `execution_profile.py` identity (#1900, [`BACKTEST_EXECUTION_CONTRACT.md`](BACKTEST_EXECUTION_CONTRACT.md)). **Deliberately not part of the execution fingerprint** (see below) | none (affects evidence pricing only) |
| Archetype execution fingerprint | `scripts/archetype_verify.py::derive_execution_fingerprint` over `EXECUTION_FINGERPRINT_COMPONENTS`, guarded by the drift guard below | certificate reuse |

## Execution fingerprint drift guard

Issue #1901 item 6.

### Purpose

`EXECUTION_FINGERPRINT_COMPONENTS` (`scripts/archetype_verify.py:130`) holds hand-bumped semantic versions. Archetype certificates are keyed on `derive_execution_fingerprint(key)`, which hashes those versions together with the archetype key.

Before this guard, nothing tied a version to the code that implements it.

### Two layers

The guard is sound by construction because the file layer catches what the function layer misses.

| Layer | What it hashes | What it is for | Failure codes |
|---|---|---|---|
| **1. Function attribution** | 739 mapped symbols (functions, constants, class defaults, settings defaults), each assigned to a fingerprint component | Says *which* component must be bumped when execution code changes. Callee and dependency closure, waivers and the order-effect audit all live here | `semantic_change_without_bump`, `unmapped_callee`, `unmapped_dependency`, `waiver_has_order_effect`, `missing_symbol`, `version_changed` |
| **2. File-level backstop** | A normalized-AST hash of every file in the execution-path module set (41 files) | Guarantees that **no** change in those files passes silently, whatever the function mapping says | `unacknowledged_module_change`, `unrecorded_backstop_file`, `backstop_file_removed` |

**The backstop module set.**

- **Globs:** `engine/src/live/**/*.py`, `engine/src/crosstrade/**/*.py`, `engine/src/tradovate/**/*.py`.
- **Explicit files:** every other file that contains a mapped symbol or a waived callee or dependency. Today these are `engine/src/config.py`, `engine/src/core/firm_configs.py`, `engine/src/core/firm_news_calendar.py`, `engine/src/data/resampling.py`, `engine/src/database/connection.py`, `engine/src/strategies/__init__.py`, `engine/src/utils/trading_calendar.py`, `scripts/execution_verify.py`.
- **Excluded:** `engine/src/backtest/execution_profile.py`, the cost/fill model (#1900). A cost-only change re-prices evidence but never changes the orders sent, so it must not reset execution certification.

`scripts/execution_verify.py` is in the set because it holds the mapped reconstruction functions. A classifier-only edit there needs an acknowledgment, not a bump.

**When a backstop file changes**, `check` fails unless the change is covered. It is covered in exactly two cases:

1. Every component whose mapped functions changed in that file has been bumped.
2. The file change is recorded with `record --acknowledge-nonsemantic "<reason>"`. The reason is stored in `backstop.acknowledgments` and reviewed in the PR.

A change that touches **no** mapped function, such as an unmapped helper, a waived notifier, or module-level code, still fails. The developer must acknowledge it as non-semantic, or map the function and bump.

New files in the set fail until they are recorded; removed files fail until they are dropped. **Waivers affect attribution only and can never hide a change:** a waived function's file is still hashed by the backstop.

### Files

| File | Role |
|---|---|
| `scripts/execution_fingerprint_sources.json` | Maps each component to its implementing symbols, each a `path` plus qualified `symbol`. A symbol can be a function or method, a module constant (`_BIMONTHLY_MONTHS`, `MINI_INSTRUMENT_MAP`), a class default (`SessionConfig.no_new_entries_minutes`) or a settings default (`Settings.ralph_crosstrade_order_format`). Records a normalized-AST `sha256`, the `recorded_version` and an `acknowledgments` log. Waivers live in `waived_dependencies` and `waived_callees`, each with a reason. The `backstop` block holds the module set, per-file hashes and file acknowledgments |
| `scripts/execution_fingerprint_guard.py` | Standard library only; never imports the code it hashes. Commands: `check`, `record [--acknowledge-nonsemantic "<reason>"]`, `diff-since <rev> [--to <rev>]` |
| `engine/tests/test_1901_fingerprint_drift_guard.py` | Exercises both layers: semantic change without a bump, missing symbol, unmapped dependency or callee, waiver order effects, backstop file change, new backstop file, and comment/whitespace-only edits (which pass). Replays the Sol review probes against a copy of the repo (listed below). Also proves certificate reuse and matrix/manifest consistency |

Sol review probes replayed against a copy of the repo:

- round 1: October added to the gold month table; `no_new_entries_minutes` 5→30; a walrus in a `_send_order_now` log argument; the order-format default flipped;
- round 2: `_transient_retry_price_guard_ok` changed from SL/2 to SL×2; `quantity / 0` in a `_send_order_now` log argument; a property read in a log argument;
- round 3: `_sl_reject_emergency_flatten` returning immediately; the faithful bypass flipped to `if False:`; the DLL condition removed from `RiskManager.can_trade`;
- round 4: `CrossTradeClient.get_positions` returning `[]`; `_strict_read_rows` returning `[]`; `orderQty=99` injected in `TradovateClient.post`; `_record_order` returning `None`. Plus an unmapped or waived helper change caught by the backstop alone;
- round 5: `Settings.ralph_live_backtest_faithful` annotation changed from `bool` to `str`. Under that annotation the input `"false"` is truthy, so faithful mode would turn on;
- round 6: `# coding: unicode_escape` prepended to `executor.py`. Also a BOM, a latin-1 cookie, and a BOM with a conflicting cookie in `crosstrade/client.py`; all fail with `unsupported_source_encoding`. An explicit utf-8 cookie passes.

### Normalization

**Source decoding.** Every guarded file is read as raw **bytes** and parsed with `compile(..., flags=ast.PyCF_ONLY_AST)`, so Python's own PEP 263 / BOM encoding detection applies exactly as it does in the interpreter.

Execution-path files must be plain UTF-8: no byte-order mark, and no coding cookie other than utf-8/utf8. A file that breaks this rule, has an invalid declaration, or does not compile makes `check` fail first with `unsupported_source_encoding` or `unparseable_source`, before anything is attributed. `record` refuses it too.

The detected encoding is also part of each file-level hash.

The guard drops only:

- comments and whitespace (the source is parsed with `ast`);
- the docstring of a module, class or function (the first string statement of its body). A bare string anywhere else is kept.

**Everything else is hashed as written:**

- **Annotations,** on parameters, return types, and annotated assignments and fields. They are runtime-significant: pydantic coerces settings by them. A constant, class default or settings symbol is hashed as its **whole statement**: target, annotation, value and every `Field(...)` argument, including the description.
- **Logging calls.** Their arguments can run code: a property, `__getitem__`, or an operator that raises (`quantity / 0`). Purity cannot be proven soundly, so a reworded log message trips the guard.
- **String literals, including embedded SQL.** Normalizing inside a literal can make distinct values collide (`'a b'` and `'a  b'`). SQL comment and whitespace edits therefore trip the guard.

An edit to any of these, even a pure wording change, needs a bump or `record --acknowledge-nonsemantic "<reason>"`.

The hash is serialized version-stably, so it does not differ between Python 3.11 and 3.13.

### Dependency and callee coverage

`check` parses every mapped function and enforces two closures.

**Dependencies (`unmapped_dependency`).** These are values a mapped function reads:

- module constants in the same file;
- constants imported from in-repo `src.*` or relative modules;
- `self.<attr>` class defaults of the owning class;
- any `ralph_*` setting, read as an attribute or as a `getattr` string, that is a field of `engine/src/config.py::Settings`.

Each must be mapped in the **same component** or listed in `waived_dependencies` with a reason. The current waivers are module logger objects and one runtime memoization cache.

**Callees (`unmapped_callee`).** These are calls that resolve statically to an in-repo function:

- `self._m()`, `cls._m()` and `Owner._m()` methods of the owning class;
- module-level functions of the same module;
- functions imported from in-repo `src.*` or relative modules.

Each must be mapped, in any component, or listed in `waived_callees` with a reason. Mapping a callee makes it a source, so its own callees and dependencies are checked in turn: coverage is transitive. A waived callee stops the traversal. Functions defined inside a mapped function are already part of its hash.

**Entry points.** The traversal is rooted at the functions in each component plus these explicit entry points:

- `StrategyExecutor.run`: the run loop. Every gate, flatten, reconcile, recovery and containment path it reaches is pulled in transitively.
- `StrategyExecutor._live_only_entry_block`.
- `RiskManager.__init__`, `can_trade`, `reset_daily`, `update_global_state`, `disable_strategy`, `enable_strategy`, `is_disabled`, and the `backtest_faithful` and `firm_floor_breaker_enabled` properties. These are every `risk.py` entry the executor reaches.
- `SessionConfig.can_enter` and `is_active`.
- The CrossTrade and Tradovate trader methods that send, cancel, flatten or read positions and orders, plus `CrossTradeClient.send_webhook`, `_request` and `_rate_limit`. All of these are called through injected objects the traversal cannot resolve.
- `CopyEpisodeTracker._arm_halt` and `arm_rejected_entry_halt`, which are also reached through an object.

Function references count as callees, so `asyncio.to_thread(self._m, ...)`, `create_task` targets and callbacks are followed too.

**Component assignment (no new components).** Adding a component would change every fingerprint target, so each newly mapped function goes into the closest existing component. A transitively discovered callee inherits the component of the function that reached it.

| Code | Component |
|---|---|
| The run loop, risk entry points, entry gates, retry rules, fault containment (quarantine, emergency and SL-overlap flatten, naked-bracket response, orphan recovery, session flatten) and copier/follower handling | `executor_order_translation`: the decision to send, suppress or close an order |
| Broker send, cancel, flatten and read methods | `crosstrade_route_protocol_order_type` |
| Session and calendar functions | `timing_session` |

Mapping a function anywhere is enough to cover a callee. A constant or setting must be mapped in the component of the function that reads it.

At this revision 739 symbols are mapped:

| Component | Mapped symbols |
|---|---|
| `executor_order_translation` | 561 |
| `strategy_signal_adapter` | 39 |
| `crosstrade_route_protocol_order_type` | 57 |
| `bracket_sizing_quantity` | 7 |
| `timing_session` | 39 |
| `instrument_contract_mapping_roll` | 23 |
| `fill_reconstruction_pnl_comparison` | 13 |

**Waiver policy.** Waivers only affect layer-1 attribution; the backstop still hashes the waived function's file. A callee may be waived only if it is pure infrastructure: DB persistence, logging, telemetry, notification or a settings read, and its return value must not drive an order decision. For that reason `_record_order` is **mapped**: its return value drives pending-fill tracking, watchers and quarantine. **No containment or copier function is waived.** Anything that sends, cancels, flattens, suppresses, pauses, resizes or retries an order is mapped, even when it runs only on a fault: changing containment still changes execution.

Each waiver needs proof in two parts:

1. **A recorded reason.** The test requires one.
2. **A mechanical audit, `waiver_order_effects`, run by `check`.** A waiver fails with `waiver_has_order_effect` if its body calls anything named like flatten, cancel, place_*, send_webhook, closeposition, quarantine, disable/enable_strategy, failure_pause, `_set_daily_loss_latch` or `_execute_*`. It also fails if the body assigns or mutates executor order and gate state: pending orders, failure pause, consecutive failures, position, quarantine, entry bar, entry counts, eval pending accounts, disabled strategies, DLL latches, flatten pending, live quantity or instrument, strategies, or daily or unrealized P&L.

A symbol that is both mapped and waived also fails. All 67 current waivers pass the audit.

<details>
<summary>Waived callees and their proof (67)</summary>

| Waived callee | Reason |
|---|---|
| `engine/src/config.py::get_settings` | settings loader; every ralph_* field it returns that a mapped function reads is guarded as a Settings.* dependency |
| `engine/src/database/connection.py::get_async_db` | DB session/timeout infrastructure: opens connections, no order side effect |
| `engine/src/database/connection.py::get_db` | DB session/timeout infrastructure: opens connections, no order side effect |
| `engine/src/database/connection.py::get_db_bounded` | DB session/timeout infrastructure: opens connections, no order side effect |
| `engine/src/live/_alert_dedup.py::acknowledge` | alert dedup/acknowledgement bookkeeping for notifications |
| `engine/src/live/_alert_dedup.py::should_fire` | alert dedup/acknowledgement bookkeeping for notifications |
| `engine/src/live/_flatten_recovery.py::format_recovery_exhausted_msg` | message formatting for notifications/logs; returns a string |
| `engine/src/live/_flatten_recovery.py::format_recovery_success_msg` | message formatting for notifications/logs; returns a string |
| `engine/src/live/_flatten_recovery.py::log_flatten_attempt` | logging helper; output only |
| `engine/src/live/canary_signal_evidence.py::exercised_signal_context` | canary telemetry; observe-only |
| `engine/src/live/copy_episode.py::notify_missed_roundtrip` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._log_copy_master_session_orphan` | logging helper; output only |
| `engine/src/live/executor.py::StrategyExecutor._log_entry_gate_blocked` | logging helper; output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_auto_flatten` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_bar_export_failed` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_basis_drift_boundary` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_canonical_feed_transition` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_copy_episode_missed_roundtrip` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_copy_follower_alert` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_copy_leg_halt` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_critical_task_down` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_dark_recovery_failing` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_ensure_subscriptions_failing` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_exit_attribution_collision` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_feed_wide_reconnect` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_flatten_cross_close_blocked` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_flatten_deadline_missed` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_flatten_failure` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_follower_account_mismatch` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_follower_divergence` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_grandfather_race` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_ibkr_recovered` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_ibkr_stuck` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_instrument_dark` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_naked_bracket` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_post_session_flatten_stuck` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_reconcile_mismatch` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_recovered_seat_leftover` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_recovery_loop_stalled` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_recovery_suppressed` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_rejection_alert` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_sl_reject_flatten` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_stale_recovery_failing` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_stale_tick_suspect` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_suspect_fill_booked` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._notify_trade` | operator notification (Telegram + alert_fires audit); output only |
| `engine/src/live/executor.py::StrategyExecutor._persist_runtime_acknowledgements` | DB persistence of operator acknowledgements |
| `engine/src/live/executor.py::StrategyExecutor._record_containment` | DB audit persistence of a decision already taken by the mapped caller |
| `engine/src/live/executor.py::StrategyExecutor._record_news_suppression` | DB audit persistence of a decision already taken by the mapped caller |
| `engine/src/live/executor.py::StrategyExecutor._record_rejection_event` | DB audit persistence of a decision already taken by the mapped caller |
| `engine/src/live/executor.py::StrategyExecutor._report_intraday_apex_telemetry` | diagnostic telemetry only since #2022 (matrix OB-02) |
| `engine/src/live/executor.py::StrategyExecutor._save_strategy_state` | DB persistence of executor state already decided by the mapped caller |
| `engine/src/live/executor.py::StrategyExecutor._schedule_candidate_evidence_write` | evidence capture; observe-only DB write |
| `engine/src/live/executor.py::StrategyExecutor._send_telegram` | operator notification; output only |
| `engine/src/live/executor.py::StrategyExecutor._shadow_execution_ledger` | #1660 shadow evidence ledger factory; observe-only |
| `engine/src/live/executor.py::StrategyExecutor._should_log_intraday_apex_diagnostic` | alert/log throttling; decides only whether to emit a message |
| `engine/src/live/executor.py::StrategyExecutor._should_log_intraday_apex_read_failure` | alert/log throttling; decides only whether to emit a message |
| `engine/src/live/executor.py::StrategyExecutor._timing_finish` | loop timing telemetry |
| `engine/src/live/executor.py::StrategyExecutor._timing_start` | loop timing telemetry |
| `engine/src/live/executor.py::_format_copy_fill_divergence_alert` | message formatting for notifications/logs; returns a string |
| `engine/src/live/executor.py::_format_naked_follower_alert` | message formatting for notifications/logs; returns a string |
| `engine/src/live/executor.py::_should_alert_for_strategy` | alert/log throttling; decides only whether to emit a message |
| `engine/src/live/executor.py::emit_canary_evaluation` | canary telemetry; observe-only |
| `engine/src/live/executor.py::emit_canary_selfcheck` | canary telemetry; observe-only |
| `engine/src/live/risk.py::RiskManager._throttled_log` | logging helper; output only |
| `engine/src/live/risk.py::RiskManager._throttled_observation_log` | logging helper; output only |
| `engine/src/live/signal_evidence.py::build_candidate_decision_evidence` | evidence capture; observe-only DB write |

</details>

### Matrix functions outside the guard

`test_every_matrix_function_is_guarded_or_documented_out_of_scope` parses every row of sections 1-5. Each function named there must be mapped in the manifest or listed in this table with a justification. A second test fails if an entry here is actually mapped, so the table cannot go stale.

| Function | Why it is outside the guard |
|---|---|
| `_clear_close_intent_if_no_open_ledger` | Dead code: no caller anywhere in `engine/src` (FL-16 uses the mapped `_clear_verified_close_intent_if_no_open_ledger` and `_release_unexecuted_close_intent`). If a caller is added, the callee closure maps it automatically |
| `_copy_episode_entry_permitted` | Reached only from `_copy_episode_entry_block_reason`, which has no caller. Copy-episode halts are retired (CP-05). If a caller is added, the callee closure maps it automatically |
| `scripts/copier_coverage_reconcile.py::_gate_evaluation` | Offline operator pre-deploy gate (DS-29), run by hand before a seat is enabled. Never imported by the executor |
| `scripts/copier_coverage_reconcile.py::evaluate` | Offline hourly reconcile; pages only (CP-07). Never imported by the executor |
| `scripts/copier_coverage_reconcile.py::main` | CLI entry of the same offline tool |
| `scripts/contract_preflight.py::run_preflight` | Offline pre-open probe on `SimRalph-Test` (DS-28). Does not gate executor entries |
| `live_strategy_entry_eligible` | PostgreSQL function (#1943 migration), not Python. Changes to it go through the migration review path |

### Workflow when the test fails

1. If the change can alter orders, fills, brackets, sizing, timing or contract choice, bump the component in `EXECUTION_FINGERPRINT_COMPONENTS` and run `scripts/execution_fingerprint_guard.py record`.
2. Otherwise run `scripts/execution_fingerprint_guard.py record --acknowledge-nonsemantic "<reason>"`. The reason is appended to that component's `acknowledgments` and is reviewed in the PR.
3. If a function was renamed or moved, edit its `symbol`/`path` in the manifest, decide step 1 or 2, then run `record`.
4. `unacknowledged_module_change`: a backstop file changed and no covering bump exists. Bump every component the message attributes, or, if nothing that can change execution moved, `record --acknowledge-nonsemantic "<reason>"`. If the message says no mapped function changed, consider mapping the changed function first. `unrecorded_backstop_file`: map any execution functions the new file adds, then `record`.
5. `unmapped_dependency` / `unmapped_callee`: add the reported symbol to the component's `sources` and run `record`. If it cannot change execution, add it to `waived_dependencies` / `waived_callees` with a reason instead. The reason is reviewed in the PR.

### Scope of invalidation

The fingerprint is a single hash over all component versions. Bumping a component in `EXECUTION_FINGERPRINT_COMPONENTS` therefore changes the fingerprint for **every** archetype key, which invalidates all certificates.

**Scoped bumps (#2182, #1901 GAP-3).** When a change can only affect part of the archetype space, bump it in `EXECUTION_FINGERPRINT_SCOPED_OVERRIDES` instead. No DB schema change is involved.

- Shape: `{component: {"<dimension>:<value>": "<version>"}}`. The dimension is one archetype-key field: `root`, `scale`, `entry_mechanic` or `band` (key = `root|scale|entry_mechanic|band`).
- Example: `{"instrument_contract_mapping_roll": {"root:GC": "instrument_roll_mapping/v2+gc-oct"}}`.
- A `root:` scope covers the root's full/micro family, read from `ApexPhaseSimulator.INSTRUMENT_CONFIG[...]["micro_equivalent"]` in `engine/src/core/apex.py`. So `root:GC` also covers MGC, and `root:SI` also covers SIL.
- `derive_execution_fingerprint(key)` resolves the effective vector per key (`resolve_execution_components`). A matching key gets `<base>+scoped[<scope>=<version>,...]` for that component, with matched scopes in sorted order. The base version is always included, so a base bump re-keys scoped keys too. An unparseable key takes every override (fail-closed).
- A key with no matching override hashes **byte-identically** to the unscoped derivation, so its stored fingerprint and certificate survive. This is pinned by golden hashes in `engine/tests/test_1901_fingerprint_drift_guard.py`.
- Guard: the manifest's `recorded_version` is the base version plus `" +scoped{...}"` when the component has overrides. Adding or changing an override is therefore a valid bump of that component, and `record` accepts it without `--acknowledge-nonsemantic`.
- A matched key's effective value is `<base>+scoped[<scope>=<version>,...]` (scopes sorted). The base version always participates, so a base bump re-keys every key, including scoped ones.
- Dropping an override while the base version is unchanged fails with `scoped_override_removed_without_bump`. It would revert matching keys to a fingerprint certified before the scoped change. Promote it by bumping the base version instead.
- A base bump that leaves any override for that component at its recorded version fails with `stale_scoped_override_on_base_bump`. In the same change, rewrite each override with a new version or remove it.
- Malformed overrides fail `check` (exit 2) and make `derive_execution_fingerprint` raise: an unknown component, an unknown dimension, a version equal to the base, or a scope value that no key can carry. Values are exact-case members of the key's closed sets: roots from `INSTRUMENT_CONFIG` plus their micro equivalents, `ARCHETYPE_SCALES`, `ARCHETYPE_BANDS`, and entry mechanics derived from `STRATEGY_REGISTRY` through `entry_mechanic_class`. A typo such as `root:GCC` or `band:Wide` would otherwise count as a bump while invalidating nothing.
- An unparseable recorded ` +scoped` identity is a hard guard error, never treated as "no overrides".
- Evidence receipts (`execution_fidelity_evidence.pinned_source_versions`) and catalog snapshots record the overrides only when non-empty, so existing receipts and hashes are unchanged.

### Excluded from execution components

Changes to the following do **not** reset execution certification. Each is listed in the manifest's `excluded_from_execution_components`, and the test asserts that none of them is ever mapped:

- `engine/src/backtest/execution_profile.py`: the cost/fill model identity (#1900). Cost-only changes re-price evidence but do not change orders.
- `session.session_slippage_multiplier`: a cost input.
- `execution_verify.decide_execution_verdict`, `classify_trade_tier` and `accumulate_window`: classifier and threshold logic.

### Certificate reuse is proven by the test

- Unchanged component versions, in any dict order, give the identical fingerprint.
- Bumping any single mapped component changes it.

### Un-bumped semantic drift found (finding F8 — bumped 2026-10-10, #2181)

**Resolution (2026-10-10, #2181 F8).** The owner decided to bump. Each of these components has changed mapped symbols in `diff-since 91496a69`, and each was bumped: `instrument_roll_mapping/v2` (12 symbols, the roll tables and `_instrument_for_nt`), `execution_verify_reconstruction/v2` (7, including `_build_session_pairs` and `_load_live_roundtrips`), `bracket_sizing/v2` (3, including `load_strategies`) and `crosstrade_webhook/v4.2:json:market_limit_stop` (21, including `place_bracket`, `place_order` and `send_webhook`). `executor_order_translation` went to `cross_trade_executor/v4.4` for the F4 dispatch-disposition change. `execution_contract.CONTRACT_MAPPING_VERSION` mirrors the roll component and was bumped to `instrument_roll_mapping/v2` with it. That module only records evidence, so its backstop entry is acknowledged as nonsemantic. The bump cost no certification evidence: on prod, the latest shadow verdicts for all 172 archetypes were already stale against the HEAD fingerprint after the #2194 bump that day. The text below is the original finding.


`diff-since 91496a69` compares the commit that set every component to v1 (2026-07-16, #1105) against HEAD. It shows that **every component's implementing code changed without a version bump**: 90 mapped symbols changed and 422 were added (they did not exist then) across all 7 components. The changed symbols include the roll tables `_BIMONTHLY_MONTHS`, `_QUARTERLY` and `_MONTHLY_EARLY_ROLL_DAYS`.

Material examples:

| Component | Version | Unbumped changes since 2026-07-16 |
|---|---|---|
| `instrument_contract_mapping_roll` | `instrument_roll_mapping/v1` | Roll rules for gold and copper (#1449), October gold (#1451), Treasuries (#1453), the index-futures third Friday (#1454), ZS (#1651) and QM (#1997) all changed contract selection |
| `fill_reconstruction_pnl_comparison` | `execution_verify_reconstruction/v1` | 15 commits, including #1359 (removed the lag-adjusted entry model), #1332 and #1523 |
| `timing_session` | `session_gate/v1` | Grain exit hours (#2003) and the session-flatten rework (#2026) |
| `executor_order_translation` | `cross_trade_executor/v4.1` | `_send_order_now` changed in #2022 and #2151, among others |

On the two commits specifically checked:

- **#2022 (`0e53676c`)** changed `_send_order_now`. It removed the Apex intraday dispatch veto and added a DLL dispatch recheck. It also changed `load_strategies`, but only in SQL comments inside the seat query. Because string literals are hashed verbatim, the guard would have required `--acknowledge-nonsemantic` for that change.
- **#2151 (`1f5a5a02`)** changed `_send_order_now` by adding the stale-mark gate.

Both are **entry-admission** changes. Neither changes order type, quantity, brackets, timing or contract, but they do change *which* orders are sent. Under the current mapping, entry-admission gates belong to `executor_order_translation`, so a semantic change of this kind requires a bump to that component under the workflow above. These two predate the manifest and are absorbed by recording it at `1f5a5a02` as the v1 baseline.

The manifest is recorded at `1f5a5a02`, which declares current code to be the v1 semantics. Whether to bump `instrument_roll_mapping` (and `execution_verify_reconstruction`) is an owner call:

- Every archetype key includes the root, so roots whose roll changed (GC, MGC, HG, ZN/ZB/UB, ES/NQ, ZS, QM) may have certificates that cover a different contract-selection mechanism.
- No archetype has been certified to date (#1095 cert rows are all `archetype_unverified`), so a bump now would have a small blast radius.
- It was not bumped here because any bump invalidates every certificate fleet-wide (see Scope of invalidation).

Reproduce with:

```bash
python3 scripts/execution_fingerprint_guard.py diff-since 91496a69
```

## Reproduce

Commands are run from the repository root unless a `cd` is shown. Use the engine venv and a private pycache:

```bash
PY=~/ralph-worktrees/fix-2013-halt-attribution/engine/.venv/bin/python   # any engine venv
export PYTHONPYCACHEPREFIX=/tmp/1901b

# Parity suite (differential replay, fail-on-skip). The runner is delivered by the #1901 replay workstream.
bash scripts/run_parity_suite.sh

# Drift guard
python3 scripts/execution_fingerprint_guard.py check            # exit 1 on drift; --json for machines
python3 scripts/execution_fingerprint_guard.py diff-since <rev> # what moved since <rev>
cd engine && $PY -m pytest tests/test_1901_fingerprint_drift_guard.py -q

# Per-control owners: run one file at a time from engine/
cd engine && $PY -m pytest tests/test_511_faithful_entry_gates.py -q   # faithful bypass (RL-14..16)
cd engine && $PY -m pytest tests/test_2143_dll_latch.py tests/test_2151_dll_mark_staleness.py -q
cd engine && $PY -m pytest tests/test_2022_activation_policy.py -q     # sanctioned stops, risk.can_trade
cd engine && $PY -m pytest tests/test_cme_halt_suppression.py tests/test_cme_halt_executor_gate.py -q   # F1, F2
cd engine && $PY -m pytest tests/test_1854_sl_overlap_flatten.py tests/test_executor_sl_bar_overlap_fidelity.py -q
```

The Test owner column names a file for every other row. Some executor tests skip when optional broker dependencies (`ib_async`) are missing. The drift guard and its tests never import the executor.

## Coverage gaps

**Rows with no test owner:**

- SG-01, SG-02, SG-05, SG-07, SG-09
- DS-10 (mini scaling), DS-21, DS-26
- FL-10 (post-session sweep), FL-32 (Tradovate)
- plus the branch-level GAPs noted inside FL-02, FL-04, FL-05, FL-07, FL-12, FL-17, FL-26, FL-28, FL-31, DS-15 and DS-25

**Broker-state adverse replays (#1901 GAP-2).** `engine/tests/parity/test_broker_adverse_1901.py` replays these through the real executor with `real_reconcile=True`: entries are booked by the real `_check_fills_crosstrade` → `_preflight_ct_entry_booking` → `_create_position` chain, the unconfirmed-entry gate is the real `_quarantine_unconfirmed_entry` / `_clear_orphan_state` against the durable seat row, and the real `_reconcile_positions` runs on its 300 s cadence. Native identity is real too: `_lookup_bound_entry_fills` applies production's account, contract, side, quantity, strategy and 120 s order-to-fill predicates to fake `nt_executions` / `live_orders` / `nt_order_events` rows built from `FakeNinjaTrader`'s fills, and a parametrized test proves each foreign field is rejected. Only the NT-feed seams are fake: CrossTrade `/positions` and those native rows come from `FakeNinjaTrader`; native rejection proof is absent; receipt writers, bracket-id capture, pages and the unrealized-mark writer are recorded. `test_harness_contract.py` fails if that mode stubs any of the decision functions listed in `REAL_RECONCILE_UNSTUBBED`.

| Case | Production path exercised | Asserted outcome |
|---|---|---|
| Late acknowledgement (fill 2 bars late, 119 s after the order row) | Pre-send quarantine (DS-15); 60 s timeout → entry-only recovery unresolved → gate kept; late fill booked by the real booker, gate released | One webhook, no duplicate. Seat held until the fill. Trip tagged `late_ack`. Only the missed backtest entry and the late live entry are technical |
| Late fill outside the 120 s identity window (3 bars, 179 s) | `_lookup_bound_entry_fills` → `live_order_identity_mismatch`; reconcile `orphan_flatten_suppressed_unresolved_quarantine` | Never booked. Seat stays quarantined, paged, no automatic close. NT's bracket closes it as `unbooked_broker_exit`, never a strategy trade |
| Acknowledgement never lands | Same, plus post-session `post_session_pending_entry_unresolved` page | Seat stays quarantined, the receipt stays pending, no trip is counted, and every diff is technical |
| Restart with an unresolved entry | `_pending_orders` is not rebuilt; `orphan_quarantine_restored` from the durable row; reconcile `orphan_flatten_suppressed_unresolved_quarantine` | No new entry, no automatic close, a page. The late fill is closed by NT brackets and reported as `unbooked_broker_exit`, never as a strategy trade |
| OCO over-fill, poll sees the flat state first | Strategy SL booked; the sibling execution opens the opposite side; reconcile `orphan_flatten_refused_missing_ledger_evidence` → `_quarantine_orphan(suppress_recovery=True)` | SL matches the backtest. The extra fill is not a trade. Seat quarantined, recovery suppressed, paged, no close |
| OCO over-fill, poll sees only the reversal | On a runtime/broker disagreement, `_check_fills_crosstrade` and `_reconcile_positions` call `_broker_contradiction_verdict`, which compares the broker net with the seat's DURABLE open `live_positions` quantity (bounded off-loop read), never the mutable runtime `current_position` | Paged; the trip is not booked as a strategy exit. Fixed D8 (#2186): an opposite-sign or larger-than-ledger broker position is not "still open" and is never adopted. The first observation is held (nothing adopted or booked); on the second consecutive one the seat is quarantined with recovery suppressed: runtime first, durable gate via the bounded, retrying `_reassert_orphan_gate`. A same-side size up to the ledger (including a lagged snapshot after a partial exit) is never a contradiction. Several open rows, or no open row while the broker contradicts runtime, is held (never adopted), paged and contained if persistent. A seat epoch taken before the read is re-checked after it, and again with a strict broker re-read under the seat lock before containing. A one-time hydration check applies the same full rule to a runtime position adopted before #2186. While contained, the open row carries `close_reason='unresolved_broker_contradiction'` (written in ONE transaction with the quarantine gate, retried together) and no ordinary strategy exit is booked against it (flat poll and reconcile refuse). Before any ordinary exit booking (flat poll, reconcile) and at restart hydration, durable `nt_executions` evidence for the open row is read (bounded, off-loop; #2173 link rule): both recorded bracket legs filled, or exit-side fill qty above the ledger qty, is contained exactly like a contradiction even if in-memory state was lost. All #2186 state is executor-level by seat id and survives hot reloads. After a restart booking fails closed: any orphan-quarantined, recovery-suppressed seat with an open row stays refused, marker or not, until its gate is cleared. The page is a detached task. Operator resolution: verify NT, flatten, then `python -m src.live.clear_orphan --strategy-id N --confirm` (row closed with realized_pnl NULL). Shared account+instrument seats keep the legacy path because their net cannot be attributed |
| Entry and bracket order types | `place_bracket` (atomic, `order_type=market`) and the #750 `place_limit_bracket` A/B | The diff compares the emitted `order_type` / `limit_price` and NinjaTrader's bracket leg types (stop / limit) with `declared_order_mechanics(fill_model)`, not a constant. Under the limit-format override every matched trade differs in order type: **open divergence D7** (dormant; ralph-live sets neither override, checked 2026-10-09) |

Technical attribution (`harness.split_diffs`) uses the OBSERVED hold: the ticks the real gate kept `orphan_quarantined_at` set, from the claim to the release. A diff is technical only when it belongs to the affected trade: a backtest entry missed inside that hold, or the late-acknowledged or over-filled live trip itself. Mechanics differences (order type, limit price, bracket leg types, entry and bracket prices) are always strategy diffs, even inside a hold. A test reproduces Sol's probe, where a late acknowledgement must not launder market-to-limit differences.

Not modeled: copy-trade follower mismatch (#1617); native NT rejections (#2113 release path); the production session-flatten path after an over-fill. The OCO-reversal replay stops before 16:59 ET because the replay's flatten is a harness `closeposition`, not `_flatten_session_strategy_claimed`.

**Unsanctioned (d) findings with no parity fixture.** F1 to F3 have unit tests for the gate itself, but no differential replay asserting backtest-versus-live behavior at those boundaries. F4 has one since #2181: `parity/test_2181_f4_transient_refusal_rearm.py`. These are candidates for the replay workstream.

**Fingerprint granularity.** The callee closure is rooted at `StrategyExecutor.run`, so almost any semantic edit to the executor trips the guard. That includes fault containment, copier handling and logging. Each such edit needs a component bump or an `--acknowledge-nonsemantic` record with a reason that is reviewed in the PR.

This is intentional: a change to execution cannot pass silently. The cost is more acknowledgments on non-semantic edits. Extracting order translation into small functions would let `executor_order_translation` be split more precisely in a future schema, but adding a component changes every fingerprint target, so it is not done here.

**Calls that cannot be resolved statically.** Callee coverage follows only calls that resolve to a known in-repo function. At this revision the mapped functions contain about 3,900 non-builtin call sites the guard cannot resolve. They fall into these groups:

| Group | Examples | How it is covered instead |
|---|---|---|
| Logger | `log.*` (~860) | Logging calls are hashed in the calling function |
| Standard library and third-party | `datetime`, `pd`, `np`, `asyncio`, `math`, `time`, `ZoneInfo`, SQLAlchemy `text` / `db.execute` | Not repo code; dependency upgrades are outside the fingerprint |
| Broker methods on injected objects | `self.ct_trader.*`, `self.trader.*`, `self.client.*`, and the `ct_trader.*` calls in `_flatten_recovery` | Mapped explicitly in `crosstrade_route_protocol_order_type`: the `CrossTradeTrader` place, flatten, cancel and read methods; `CrossTradeClient.send_webhook`, `_request` and `_rate_limit`; and the `TradovateTrader` place, cancel, modify, flatten and read methods |
| Still unmapped | `self.contracts.*` (Tradovate contract lookup) and `self.md_feed.{get_bars, is_ready}` (IBKR market-data feed) | Inputs to signals and contracts, not order mechanics. Listed as a gap |
| Methods on data objects | `strategy.*`, `account.*`, row and evidence objects | `strategy.session.is_active` resolves to the mapped `SessionConfig.is_active` |
| Strategy implementations | `module.generate_signals`, through `_get_strategy_module` | Strategy alpha: identified by winner and parameters, not by the execution fingerprint |

**Per-component certificate invalidation.** Since #2182 this is available through scoped bumps (see Scope of invalidation). A scoped bump is only as narrow as its declared scope, and the guard cannot prove that a change is confined to that scope. That judgment is reviewed in the PR, the same way a base bump is.

**C# add-ons.** These are not hashed; the guard is Python-AST only. The `crosstrade_route_protocol_order_type` mapping therefore covers the Python side of the route only.

**Prop-firm DLL modeling.** The core Apex simulator (`engine/src/core/apex.py`, `firm_configs.py`) models firm daily-loss rules, but the vectorized strategy backtest does not. The sanctioned per-seat DLL exits on the 8 DLL seats have no backtest counterpart for decision-parity comparison.
