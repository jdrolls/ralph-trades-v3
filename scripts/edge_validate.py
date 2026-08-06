#!/usr/bin/env python3
"""
Edge-Validated Engine — OOS backtest re-score (issue #486, PRD §8.1)

The edge-robustness gate of the Forward-Test → Evidence-Based Verification Pipeline.
Re-scores a discovered winner in BACKTEST on out-of-sample data that arrived strictly
AFTER its discovery boundary (`winners.discovery_data_end`); passes (`edge_validated`)
only if the edge demonstrably generalizes — the OOS expectancy confidence interval
excludes zero AND stays within a bound of the discovery-time expectancy, over ≥N OOS
trades, scored with a worst-case (conservative) fill.

Properties (PRD §8.1):
  * Per-WINNER, backtest-only — NO sim seat consumed (fan out freely across all winners).
  * Conservative fill: pessimistic slippage tier (worst-case spread/slippage).
  * Fail-SAFE: a missing / uncomputable / non-finite / NaT mark, a backtest error, a
    NULL discovery boundary, or a split/CI exception DEFERS (stays 'discovered') — it
    never passes on bad data.
  * Writes per-winner `winners.edge_status` + OOS metrics through a scoped, single-row
    UPDATE (WHERE id=:wid). There is NO trigger on `winners`; the guarded
    promote_live_strategy() function gates per-SEAT live promotion, not per-winner edge.

Verdict polarity:
  * edge_validated  — ≥N OOS trades, CI lower bound > 0, AND OOS expectancy within a bound
                      of a POSITIVE discovery-time expectancy.
  * edge_rejected   — ≥N OOS trades, clean marks, but CI includes zero, OR the discovery
                      baseline was non-positive (overfit signature), OR OOS below the bound.
  * discovered (DEFER) — sub-N OOS trades, OR any missing/uncomputable/NaT/non-finite mark,
                          OR an uncomputable discovery baseline (re-scores later; edge_status
                          is non-terminal).

ONE-SHOT APPEAL (issue #1473, epic #1469 L1 v2): `edge_rejected` is appealable exactly once.
A rejected winner is re-scored at the LATER of 90 days post-discovery and OOS n reaching 2x
the first test's n, decided at a STRICTER bar (CI 95% -> 97.5%) — pass flips it back to
`edge_validated`, fail lands `edge_rejected_final`, which is TERMINAL and re-scored by no
mode. A not-ripe or deferred appeal writes NOTHING and keeps its single look. The frozen set
is therefore {edge_validated, edge_rejected_final}, not {edge_validated, edge_rejected}.
Overturn rate (passed/decided) is the kill-switch measurement: sustained >40% means L1's
thresholds must be re-derived. Requires migrate_2026-08-06_1473_edge_appeal.sql — APPLY THE
MIGRATION BEFORE DEPLOYING THIS FILE (without it, appeals degrade off with a loud warning).

CONSERVATIVE-TP FILL (PRD §10 risk S8 — issue #494, FIXED behind a flag): the shared
`VectorizedBacktester` historically applied adverse slippage to entries / stop exits /
session exits but filled take-profit exits at the exact target (no slippage), making the
"conservative fill" worst-case on the losing side but mildly optimistic on TP exits → a
slight OVER-estimate of the true conservative edge. edge_validate now opts into a symmetric
worst-case fill via the `conservative_tp_fill` instrument-config flag (long TP fills at
target*(1 - eta*vol), short at target*(1 + eta*vol)). The flag defaults OFF in the shared
engine, so every OTHER backtest consumer (weekly refresh, execution_verify, discovery) is
unchanged — no global re-pricing (PRD §5.3 / §9.4). Pass `--tp-optimistic-fill` (with
`--dry-run`) to reproduce the legacy TP-optimistic verdicts for delta measurement. Using
the pessimistic tier (η=0.10) remains strictly more conservative than the weekly refresh's
standard tier (η=0.05).

CAUSALITY ASSUMPTION: OOS trades are produced by running the strategy over full history and
splitting by entry time (same data contract as scripts/refresh_winner_scores.py). This is
correct ONLY if every strategy's signal generation is causal (no centered windows, future-bar
labels, or full-frame normalization). That property is inherited from the existing strategies
and the proven template — it is not re-established here.

NOTE — only stdlib is imported at module top. pandas / numpy / sqlalchemy / src.* are
imported LAZILY inside the functions that need them so the pure decision/CI logic
(`decide_edge_verdict`, `compute_expectancy_ci`) is importable and unit-testable without
the engine venv (and immune to sibling-test sys.modules pollution).

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/edge_validate.py                       # all discovered winners
    python ../scripts/edge_validate.py --winner-id <uuid>    # single winner
    python ../scripts/edge_validate.py --strategy-id 243     # winner behind a live strategy id
    python ../scripts/edge_validate.py --limit 20 --dry-run  # compute, do NOT write
    python ../scripts/edge_validate.py --min-oos-trades 30 --expectancy-bound-frac 0.5
"""

import sys
import os
import argparse
import math
import random
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime
from functools import partial
from typing import Optional

# Worker-pool start method = "fork" by design: the parent pre-loads each
# instrument's 1m bars ONCE into DataLoader._global_cache (a class-level dict)
# and then forks, so workers inherit the populated cache copy-on-write and get
# cache hits instead of concurrently loading the same parquets. Fork safety:
# main() closes all DB sessions, disposes the SQLAlchemy pool, and does no
# threaded work before forking, so no held lock / open fd is inherited.
# Module-level so the determinism test can pin it.
_MP_START_METHOD = "fork"

# Conservative fill = the worst-case slippage tier. Kept as a literal fallback so the
# decision/CI path never needs src.config (which would drag the engine venv into tests).
# Cross-checked against engine/src/config.py SLIPPAGE_TIERS["pessimistic"] = 0.10 at write time.
CONSERVATIVE_SLIPPAGE_ETA_FALLBACK = 0.10

# Defaults (tunables — PRD §13). Overridable on the CLI.
DEFAULT_MIN_OOS_TRADES = 20          # floor ~20–30 (PRD §8.1)
DEFAULT_CI_CONFIDENCE = 0.95
DEFAULT_CI_BOOTSTRAP = 2000
DEFAULT_EXPECTANCY_BOUND_FRAC = 0.5  # OOS expectancy must be ≥ frac × discovery expectancy
DEFAULT_CI_SEED = 486                # deterministic bootstrap (reproducible verdicts)
HARD_MIN_OOS_TRADES = 2              # never validate on fewer than this, regardless of CLI

# A mass run where >this fraction of winners DEFER due to ERROR/uncomputable marks (not
# benign "no OOS data yet") signals a systemic break (config/loader/data) → loud alarm.
ERROR_DEFER_ALARM_FRACTION = 0.25

# ── One-shot appeal (#1473, epic #1469) ──────────────────────────────────────
# `edge_rejected` is no longer a life sentence. Each rejected winner gets EXACTLY
# ONE pre-registered re-test at a STRICTER bar; pass → 'edge_validated', fail →
# 'edge_rejected_final' (terminal, never re-scored again by any mode).
#
# Why one look at a stricter bar: unbounded re-testing is resurrect-until-lucky
# (multiple comparisons). One pre-registered look with a corrected threshold is
# standard sequential-testing hygiene — it fixes unlucky-cohort permanence without
# institutionalizing cherry-picking.
EDGE_REJECTED_FINAL = "edge_rejected_final"
# The appeal is ripe at the LATER of: 90 days post-DISCOVERY, and OOS trades having
# reached 2x the first test's n. Keying the calendar leg off DISCOVERY (not the
# rejection) is deliberate: nothing timestamps a rejection today (epic sibling
# #1470 owns that), and discovery date is populated for every winner.
APPEAL_WINDOW_DAYS = 90
APPEAL_OOS_MULTIPLE = 2.0
# Paying for the second look: 95% → 97.5% CI confidence.
DEFAULT_APPEAL_CI_CONFIDENCE = 0.975
# Appeals are drained oldest-first in bounded batches so a 4k+ backlog never
# starves the nightly 'discovered' drain it shares a timeout with.
DEFAULT_APPEAL_BATCH_SIZE = 200
# Kill-switch criterion: a SUSTAINED overturn rate above this means L1's thresholds
# are rejecting real edges and must be re-derived (and "remove the gate entirely"
# reopens WITH data). This ratio is the direct measurement of the
# calendar-executioner false-negative hypothesis.
APPEAL_OVERTURN_KILL_SWITCH = 0.40
# Below this many DECIDED appeals the ratio is noise: report it, never trip on it.
# (A gate that fires under its own sample floor is as wrong as one that fail-opens.)
APPEAL_OVERTURN_MIN_SAMPLE = 50


# ─────────────────────────────────────────────────────────────────────────────
# Pure logic — no heavy deps, fully unit-testable in isolation.
# ─────────────────────────────────────────────────────────────────────────────
def compute_expectancy_ci(
    profits,
    confidence: float = DEFAULT_CI_CONFIDENCE,
    n_boot: int = DEFAULT_CI_BOOTSTRAP,
    seed: int = DEFAULT_CI_SEED,
):
    """Percentile-bootstrap CI of the per-trade expectancy (mean profit).

    Returns (expectancy, ci_low, n). Returns (None, None, 0) when uncomputable so the
    caller fail-safes. A bootstrap (vs a t-interval) is robust to the heavy-tailed,
    skewed per-trade P&L distributions futures strategies produce.

    Fail-safe inputs: an empty list, or any non-finite (NaN/inf/None) value, yields
    (None, None, 0) — a missing/uncomputable mark must DEFER, never pass. A single trade
    yields (mean, None, 1): ci_low=None forces the fail-safe path in ANY caller, so the
    function is safe-by-construction rather than safe-by-caller-discipline.

    Production scale (~9,600 winners): a seeded numpy path is used when numpy is importable;
    a deterministic stdlib path is the fallback for minimal/test envs. Both are seeded and
    correctness-equivalent (a different RNG stream → a different but equally-valid bootstrap
    estimate); the tests assert determinism + sign, never an exact cross-path value.
    """
    if profits is None:
        return (None, None, 0)
    vals = list(profits)
    n = len(vals)
    if n == 0:
        return (None, None, 0)
    # Any non-finite mark poisons the whole sample → fail-safe (never pass on bad bars).
    for v in vals:
        if v is None or not math.isfinite(v):
            return (None, None, 0)

    mean = sum(vals) / n
    if n == 1:
        # A single trade cannot bound a CI → ci_low=None forces the caller to fail-safe.
        return (mean, None, 1)

    boot_list = None
    try:
        import numpy as np  # type: ignore
        arr = np.asarray(vals, dtype=np.float64)
        rng_np = np.random.default_rng(seed)
        # Chunk the (n_boot, n) index draw to bound memory for very high trade counts.
        chunk = max(1, min(n_boot, 2_000_000 // max(1, n)))
        boot_means = np.empty(n_boot, dtype=np.float64)
        done = 0
        while done < n_boot:
            take = min(chunk, n_boot - done)
            idx = rng_np.integers(0, n, size=(take, n))
            boot_means[done:done + take] = arr[idx].mean(axis=1)
            done += take
        boot_means.sort()
        boot_list = boot_means
    except Exception:
        # Correctness-equivalent stdlib fallback (slower, no numpy). NOT a degraded path —
        # it computes the same statistic, only with a different seeded stream.
        rng = random.Random(seed)
        boot_list = sorted(
            sum(vals[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot)
        )

    alpha = (1.0 - confidence) / 2.0
    lo_idx = int(alpha * n_boot)
    if lo_idx >= n_boot:
        lo_idx = n_boot - 1
    ci_low = float(boot_list[lo_idx])
    return (mean, ci_low, n)


def decide_edge_verdict(
    oos_expectancy: Optional[float],
    oos_ci_low: Optional[float],
    oos_n: Optional[int],
    insample_expectancy: Optional[float],
    min_oos_trades: int,
    expectancy_bound_frac: float,
):
    """Pure edge verdict. Returns (edge_status, reason). Never raises.

    Gate order (falls through only on success):
      1. fail-safe   — any uncomputable/non-finite OOS metric → DEFER ('discovered').
      2. sub-N       — fewer than max(HARD_MIN, min_oos_trades) OOS trades → DEFER.
      3. CI>0        — CI lower bound must exclude zero → else 'edge_rejected'.
      4. baseline    — uncomputable discovery expectancy → DEFER; non-positive → 'edge_rejected'
                       (overfit signature: didn't work in-sample); positive → the bound gate.
      5. within-bound— OOS expectancy ≥ frac × discovery expectancy → else 'edge_rejected'.
      6. pass        → 'edge_validated'.
    """
    effective_min = max(HARD_MIN_OOS_TRADES, int(min_oos_trades))

    # 1. Fail-safe: uncomputable mark → DEFER, never pass.
    if oos_expectancy is None or oos_ci_low is None or oos_n is None:
        return ("discovered", "defer: OOS metrics uncomputable (missing/NaN mark) — fail-safe, never pass")
    if not (math.isfinite(oos_expectancy) and math.isfinite(oos_ci_low)):
        return ("discovered", "defer: non-finite OOS metric — fail-safe, never pass")

    # 2. Sub-N → DEFER (stay discovered; NOT rejected — more data may arrive).
    if oos_n < effective_min:
        return ("discovered", f"defer: {oos_n} OOS trades < min {effective_min}")

    # 3. CI must exclude zero (lower bound strictly positive).
    if oos_ci_low <= 0:
        return ("edge_rejected", f"reject: OOS expectancy CI includes zero (ci_low={oos_ci_low:.4f} <= 0)")

    # 4. Discovery-time baseline. An uncomputable baseline can't anchor the bound → DEFER.
    #    A non-positive baseline (lost/break-even money in-sample) but positive OOS is the
    #    signature of overfit-to-OOS / a data artifact, NOT generalization → REJECT.
    if insample_expectancy is None or not math.isfinite(insample_expectancy):
        return ("discovered", "defer: discovery-time (in-sample) expectancy uncomputable — fail-safe, never pass")
    if insample_expectancy <= 0:
        return ("edge_rejected",
                f"reject: non-positive discovery-time expectancy ({insample_expectancy:.4f}) — overfit signature")

    # 5. Within a bound of the (positive) discovery-time expectancy.
    floor = expectancy_bound_frac * insample_expectancy
    if oos_expectancy < floor:
        return ("edge_rejected",
                f"reject: OOS expectancy {oos_expectancy:.4f} < "
                f"{expectancy_bound_frac:.2f}×discovery {insample_expectancy:.4f} (floor {floor:.4f})")

    # 6. Edge generalizes.
    return ("edge_validated",
            f"validated: ci_low={oos_ci_low:.4f}>0, n={oos_n}, oos_exp={oos_expectancy:.4f}")


def appeal_is_due(created_at, now=None, window_days: int = APPEAL_WINDOW_DAYS) -> bool:
    """Has the CALENDAR leg of the appeal schedule arrived (90 days post-discovery)?

    Fail-safe: an unknown/unparseable discovery date is NOT due — an appeal is a
    one-shot resource, and spending it on a winner whose schedule we cannot
    establish is strictly worse than waiting.
    """
    if created_at is None:
        return False
    ref = now if now is not None else datetime.now()
    try:
        # Both sides naive-UTC by construction (winners.created_at is `timestamp
        # without time zone`); tolerate an aware value rather than raising.
        if getattr(created_at, "tzinfo", None) is not None:
            created_at = created_at.replace(tzinfo=None)
        if getattr(ref, "tzinfo", None) is not None:
            ref = ref.replace(tzinfo=None)
        return (ref - created_at).days >= window_days
    except Exception:
        return False


def decide_appeal_outcome(
    base_status: Optional[str],
    base_reason: str,
    oos_n: Optional[int],
    first_oos_n: Optional[int],
    oos_multiple: float = APPEAL_OOS_MULTIPLE,
):
    """Map a stricter-bar re-score onto the ONE-SHOT appeal state machine.

    ``base_status`` is ``decide_edge_verdict``'s verdict computed at the STRICTER
    appeal CI. Returns ``(edge_status, reason, appeal_consumed)``.

    Three outcomes, and only one of them spends the appeal:

      * NOT RIPE / DEFER → stays 'edge_rejected', ``appeal_consumed=False``.
        The winner keeps its single look for a later run. Nothing is written (see
        _persist's caller), so the first test's n stays authoritative — otherwise
        the 2x target would recede by exactly the amount it just grew, and the
        appeal could never become ripe.
      * PASS  → 'edge_validated',      consumed. The rejection is overturned.
      * FAIL  → 'edge_rejected_final', consumed. Terminal; no third look exists.

    Never raises: an unusable input resolves to the non-consuming branch.
    """
    # Ripeness (the OOS leg of "whichever is later"). Checked BEFORE the verdict is
    # honoured so a lucky early re-score cannot spend the appeal ahead of schedule.
    if first_oos_n is None:
        return ("edge_rejected",
                "appeal not ripe: first-test OOS n unknown — cannot establish the "
                f"{oos_multiple:g}x threshold; appeal preserved", False)
    try:
        required = int(math.ceil(oos_multiple * int(first_oos_n)))
    except Exception:
        return ("edge_rejected",
                "appeal not ripe: first-test OOS n unusable; appeal preserved", False)
    if oos_n is None or oos_n < required:
        return ("edge_rejected",
                f"appeal not ripe: OOS n={oos_n} < {oos_multiple:g}x first-test n="
                f"{first_oos_n} (need {required}); appeal preserved", False)

    if base_status == "edge_validated":
        return ("edge_validated", f"appeal PASSED at the stricter bar — {base_reason}", True)
    if base_status == "edge_rejected":
        return (EDGE_REJECTED_FINAL,
                f"appeal FAILED at the stricter bar — {base_reason}; TERMINAL, no third look", True)

    # decide_edge_verdict DEFERred (uncomputable/non-finite mark, sub-N, uncomputable
    # baseline). A defer is not a decision — it must never spend the appeal, and it
    # must never launder a rejection back into 'discovered'.
    return ("edge_rejected",
            f"appeal deferred (not decided, appeal preserved) — {base_reason}", False)


# ─────────────────────────────────────────────────────────────────────────────
# Backtest + DB — heavy deps imported lazily here, not at module top.
# ─────────────────────────────────────────────────────────────────────────────
def _conservative_slippage_eta() -> float:
    """The worst-case slippage tier from config; literal fallback ONLY on ImportError.

    Narrow except (ImportError) by design: a KeyError/TypeError from a changed config
    schema must surface loudly, not silently fall back to a possibly-stale (and less
    conservative) literal — that would quietly undermine the worst-case-fill guarantee.
    """
    try:
        from src.config import SLIPPAGE_TIERS  # type: ignore
    except ImportError:
        return CONSERVATIVE_SLIPPAGE_ETA_FALLBACK
    return float(SLIPPAGE_TIERS["pessimistic"])


def _get_instrument_config(
    symbol: str,
    slippage_eta: float,
    conservative_tp_fill: bool = False,
    tod_slippage: bool = False,
) -> Optional[dict]:
    """Backtester instrument config (mirrors refresh_winner_scores.py) with the conservative eta.

    conservative_tp_fill defaults False so the shared caller execution_verify.py
    (which doesn't pass it) stays byte-identical (#494 S8). tod_slippage also
    defaults OFF for byte-identical existing callers (#598).
    """
    from src.core.apex import ApexPhaseSimulator  # type: ignore

    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    return {
        "symbol": base,
        "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
        "point_value": apex_cfg["point_value"],
        "fee": apex_cfg["fee"],
        "slippage_eta": slippage_eta,
        "conservative_tp_fill": conservative_tp_fill,
        "tod_slippage": tod_slippage,
    }


def mask_signals_to_entry_session(signals, index, entry_session, boundary_grace_secs=0,
                                  entry_offset_secs=60):
    """#1089: mask entry signals to the bars a session-gated live seat could actually enter.

    `index` is the backtest's 1m DatetimeIndex (naive-UTC by project convention);
    `entry_session` is a `src.live.session.SessionConfig`.

    `signals` is what `strategy.generate_signals` returns — in production a DataFrame whose
    `entry_long` / `entry_short` columns are the only ones `VectorizedBacktester.run` reads.
    ONLY the `entry_*` columns are masked: EXITS ARE NOT TOUCHED, because a position opened
    in-session must still exit whenever the simulator exits it. A bare boolean Series is also
    accepted (the simple shape used by tests and any single-signal caller). A DataFrame with
    no `entry_*` column raises, so `run_full_backtest`'s fail-safe reports a loud WARN rather
    than silently returning an unmasked frame that only LOOKS gated.

    `entry_offset_secs` (default 60 = one 1m bar) is why the gate is evaluated at the bar the
    simulator actually ENTERS on, not the signal bar. `VectorizedBacktester` enters at the NEXT
    bar's open (`entry_idx = i + 1` on the 1m frame), so gating the signal bar admits entries the
    live executor would refuse: a 15:54 ET signal under RTH passes `can_enter`, but its 15:55
    entry is inside `no_new_entries_minutes` and the live seat would never take it. Evaluating at
    `bar + entry_offset_secs` closes that hole at the session-END boundary.

    `boundary_grace_secs` keeps #590's open-boundary pairing intact. #590 deliberately did
    NOT pre-filter entries because a signal forming just before the open (09:28) that the live
    seat executes just after it (09:31) is a LEGITIMATE pair; dropping the backtest side would
    orphan that live trade into `unmatched_live`. A bar is therefore kept when `can_enter` is
    true at the bar itself OR `boundary_grace_secs` later, so pre-open boundary signals survive
    while genuinely overnight ones (03:00 ET) still do not. Pass the caller's timing tolerance.

    `SessionConfig.can_enter` is a pure function of (weekday, wall-clock ET time): the
    maintenance-halt gate (`in_cme_maintenance_halt`) and the end-of-session cutoff both
    compare ET wall-clock only, and CME holidays are deliberately not modelled. So we
    evaluate `can_enter` once per DISTINCT (weekday, hour, minute) — at most 10,080 keys —
    instead of once per bar, which keeps a multi-year 1m frame cheap.

    Raises on a malformed session/index; `run_full_backtest` owns the fail-safe.
    """
    import pandas as pd  # type: ignore
    from datetime import datetime as _dt, timedelta as _td
    from zoneinfo import ZoneInfo  # type: ignore

    et = ZoneInfo("America/New_York")
    grace = _td(seconds=max(0, int(boundary_grace_secs or 0)))
    step = _td(seconds=max(0, int(entry_offset_secs or 0)))
    idx = pd.DatetimeIndex(index)
    if len(signals) != len(idx):
        raise ValueError(
            f"signals length {len(signals)} != index length {len(idx)}; masking is positional")
    if idx.tz is None:
        idx_et = idx.tz_localize("UTC").tz_convert(et)
    else:
        idx_et = idx.tz_convert(et)

    keys = pd.DataFrame({"dow": idx_et.dayofweek, "h": idx_et.hour, "m": idx_et.minute})
    # A representative ET datetime per distinct key. 2026-06-01 is a Monday, so adding
    # `dow` days lands on the matching weekday; the date itself is irrelevant to can_enter.
    allowed = {}
    for dow, h, m in keys.drop_duplicates().itertuples(index=False):
        # Probe the bar the simulator ENTERS on (bar + one 1m step), not the signal bar.
        probe = _dt(2026, 6, 1 + int(dow), int(h), int(m), tzinfo=et) + step
        ok = bool(entry_session.can_enter(probe))
        if not ok and grace:
            # Open-boundary grace only: after the end-of-session cutoff can_enter stays False
            # for the rest of the session, so this can never re-admit a late entry.
            ok = bool(entry_session.can_enter(probe + grace))
        allowed[(int(dow), int(h), int(m))] = ok

    mask = pd.Series([allowed[k] for k in zip(keys["dow"], keys["h"], keys["m"])], index=idx)

    if hasattr(signals, "columns"):
        entry_cols = [c for c in signals.columns if str(c).startswith("entry")]
        if not entry_cols:
            raise ValueError(
                f"signals frame has no entry_* column to gate (columns={list(signals.columns)})")
        out = signals.copy()
        for col in entry_cols:
            out[col] = out[col].to_numpy().astype(bool) & mask.to_numpy()
        return out

    values = signals.to_numpy() if hasattr(signals, "to_numpy") else list(signals)
    return pd.Series([bool(v) and m for v, m in zip(values, mask.to_numpy())], index=idx)


def _zero_trade_diag(df_1m, signals) -> dict:
    """Why did a clean backtest produce zero trades? (#1366)

    Returns {"entry_signals": int, "session_blocked": int} — total entry-signal bars, and how
    many of them sit on bars the Apex session-close mask blocks (the backtester can NEVER
    enter on those, so a fully-blocked signal set is a PERMANENTLY dead parameter combo, not
    a transient miss). Best-effort: any failure returns {} so a diagnostic problem can never
    turn a benign zero-trade result into an error.
    """
    try:
        import numpy as np  # type: ignore
        from src.backtest.vectorized import session_close_mask  # type: ignore

        # Cast BEFORE the OR: an object-dtype signal column makes `|` raise, and a raised
        # diagnostic (caught below) would silently degrade the persisted reason to "no diagnostic".
        ent = signals["entry_long"].values.astype(bool) | signals["entry_short"].values.astype(bool)
        mask = session_close_mask(df_1m)
        if len(ent) != len(mask):
            return {}
        return {
            "entry_signals": int(np.count_nonzero(ent)),
            "session_blocked": int(np.count_nonzero(ent & mask)),
        }
    except Exception:
        return {}


def run_full_backtest(
    strategy_type_id: str,
    instrument_id: str,
    params: dict,
    slippage_eta: float,
    conservative_tp_fill: bool = False,
    tod_slippage: bool = False,
    *,
    entry_session=None,
    entry_session_grace_secs: int = 0,
    trading_day_entries: bool = False,
) -> dict:
    """Run ONE full-history backtest with conservative fill.

    Returns {"trades_df": DataFrame} (cols incl. EntryTime, Profit) or {"error": str}.
    Any failure path returns {"error": ...} so the caller fail-safes (DEFER), never passes.

    entry_session (#1089, keyword-only, default None → byte-identical to the pre-#1089
    behaviour for every existing caller): a `SessionConfig` restricting which bars the
    counterfactual may ENTER on. #590 filtered off-session backtest *entries* out of the
    coverage gap AFTER the simulation, which removed their count but never their
    OCCUPANCY — the simulator still opened overnight positions and held them into RTH, so
    the counterfactual was stuck in a trade while the RTH-gated live seat was flat and took
    the in-session entry. That live trade then had no counterpart and was booked as
    `unmatched_live` "possible overtrading" (issue #1089: 66-81% of the unmatched-live
    trades on the blocked MNQ donchian seats occurred while the counterfactual was already
    in a position). Gating entries BEFORE the simulation makes the counterfactual's position
    state mirror what the live executor could actually have held.

    conservative_tp_fill defaults False so the shared caller execution_verify.py
    stays byte-identical; edge_validate's own verdict path passes True for the
    worst-case (adverse-TP) fill (#494 S8). tod_slippage defaults OFF for
    byte-identical existing callers (#598).
    """
    import pandas as pd  # type: ignore
    from src.data.loader import DataLoader  # type: ignore
    from src.strategies import get_strategy  # type: ignore
    from src.backtest.vectorized import VectorizedBacktester  # type: ignore
    from src.backtest.signal_align import align_signals_to_1m  # type: ignore

    symbol = instrument_id.split(".")[0]
    inst_config = _get_instrument_config(
        symbol, slippage_eta, conservative_tp_fill, tod_slippage
    )
    if not inst_config:
        return {"error": f"No instrument config for {symbol}"}

    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        return {"error": f"Strategy not found: {e}"}

    loader = DataLoader()
    params_copy = dict(params or {})
    params_copy.pop("contract_size", None)

    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        return {"error": f"Data load: {e}"}

    if df_1m is None or df_1m.empty:
        return {"error": f"No data for {symbol}"}

    try:
        signals = strategy.generate_signals(data, params_copy)
    except Exception as e:
        return {"error": f"Signal gen: {e}"}

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m.index, base_timeframe=base_tf
    )

    # #1089: gate ENTRIES to the live seat's session BEFORE simulating, so the
    # counterfactual's occupancy mirrors the live seat's.
    #
    # A mask failure DEFERS (returns {"error": ...}), it does not fall back to the ungated
    # counterfactual. Falling back looked safe — ungated is the pre-#1089 behaviour — but it
    # is not uniformly stricter: on seat 255 the ungated run scored HIGHER coverage (0.286 vs
    # 0.233) and only unmatched_live moved the other way, so "ungated" is a different verdict,
    # not a conservative one. Silently scoring a seat against a counterfactual the caller did
    # not ask for is exactly the failure this module's contract forbids; insufficient or
    # untrustworthy evidence DEFERS. (Cross-vendor review of PR #1141, HIGH.)
    #
    # An all-False mask is NOT a failure — a strategy that only fires off-session legitimately
    # produces no in-session entries, and the caller already handles an empty trades_df.
    if entry_session is not None:
        try:
            signals = mask_signals_to_entry_session(
                signals, df_1m.index, entry_session, entry_session_grace_secs)
        except Exception as e:
            print(f"WARN: #1089 entry-session mask failed for {symbol}: {e} — DEFERRING")
            return {"error": f"entry-session mask failed: {e}"}

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    # The caller owns entry-model provenance.  Pass the resolved per-run value directly
    # into the instrument config rather than relying on the process environment, which
    # cannot safely represent mixed calendar/trading-day seats in one worker pool.
    inst_config = dict(inst_config)
    inst_config["trading_day_entries"] = bool(trading_day_entries)
    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(
            df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
            entry_offset_bars=entry_offset_bars,
        )
    except Exception as e:
        return {"error": f"Backtest: {e}"}

    if trades_df is None or len(trades_df) == 0:
        return {"trades_df": trades_df, "zero_trade_diag": _zero_trade_diag(df_1m, signals)}
    return {"trades_df": trades_df}


def _coerce_boundary_for_index(boundary, entry_series):
    """Make `boundary` comparable to an EntryTime Series (tz-localize if the series is tz-aware)."""
    import pandas as pd  # type: ignore

    ts = pd.Timestamp(boundary)
    try:
        tz = getattr(entry_series.dt, "tz", None)
    except Exception:
        tz = None
    if tz is not None and ts.tz is None:
        ts = ts.tz_localize(tz)
    elif tz is None and ts.tz is not None:
        ts = ts.tz_localize(None)
    return ts


def split_oos_insample(trades_df, boundary, date_granular_boundary: bool = True):
    """Split per-trade Profit by EntryTime at the discovery boundary.

    Returns (oos_profits: list[float], insample_profits: list[float], bad_mark: bool).

    OOS purity (ISC-2): when the boundary is date-granular (midnight, the shape a
    DATE::timestamp backfill produces), the ENTIRE training-end calendar day is in-sample and
    OOS starts the next day — otherwise same-training-day intraday trades leak into OOS and can
    inflate the verdict to a false edge_validated (Forge C1). A sub-day boundary splits exactly.

    date_granular_boundary (default True) keeps that calendar-day rule for a `discovery_data_end`
    cutoff. Pass FALSE when the boundary is a precise INSTANT (e.g. the #598 session-grid
    train/select-validation quantile, which is an actual EntryTime): an exact-midnight instant
    must then split EXACTLY (`EntryTime <= boundary`), NOT pull the whole day in-sample — else
    same-day-after-midnight trades wrongly land on the train side of a nested holdout (Forge HIGH).

    bad_mark is True if ANY trade (either window) has a non-finite Profit OR a NaT EntryTime —
    such a trade cannot be trusted or placed relative to the boundary, so the whole split is
    untrustworthy → the caller DEFERS (fail-safe, never pass on bad data).
    """
    import pandas as pd  # type: ignore

    if trades_df is None or len(trades_df) == 0:
        return ([], [], False)
    if "EntryTime" not in trades_df.columns or "Profit" not in trades_df.columns:
        # Unexpected shape → uncomputable (fail-safe DEFER).
        return ([], [], True)

    df = trades_df
    # Normalize EntryTime to naive (via UTC) so a column mixing tz-aware/naive never raises.
    entry = pd.to_datetime(df["EntryTime"], errors="coerce", utc=True)
    try:
        entry = entry.dt.tz_convert(None)
    except (TypeError, AttributeError):
        pass
    profit = pd.to_numeric(df["Profit"], errors="coerce")

    bound_ts = _coerce_boundary_for_index(boundary, entry)
    nat_mask = entry.isna()

    if date_granular_boundary and bound_ts == bound_ts.normalize():
        # Date-granular boundary → whole training-end calendar day is in-sample.
        oos_mask = (~nat_mask) & (entry.dt.normalize() > bound_ts.normalize())
        insample_mask = (~nat_mask) & (entry.dt.normalize() <= bound_ts.normalize())
    else:
        # Exact instant: split strictly at the boundary (used for the session-grid val boundary,
        # where a midnight EntryTime must NOT pull its whole day to the in-sample/train side).
        oos_mask = (~nat_mask) & (entry > bound_ts)
        insample_mask = (~nat_mask) & (entry <= bound_ts)

    # ANY NaT entry or ANY non-finite Profit (either window) → fail-safe DEFER.
    bad_mark = bool(
        nat_mask.any()
        or profit.isna().any()
        or profit.map(lambda x: not math.isfinite(x)).any()
    )

    oos_profits = [float(x) for x in profit.loc[oos_mask].tolist() if x is not None and math.isfinite(x)]
    insample_profits = [float(x) for x in profit.loc[insample_mask].tolist() if x is not None and math.isfinite(x)]
    return (oos_profits, insample_profits, bad_mark)


def compute_winner_verdict(winner: dict, args, slippage_eta: float) -> dict:
    """Compute the edge verdict for one winner with no DB access.

    Every fail-safe DEFER that stems from an ERROR/uncomputable condition (NULL boundary,
    backtest error, bad mark, split/CI exception) sets result['is_error_defer']=True so the
    orchestrator can distinguish a systemic break from a benign 'no OOS data yet' DEFER.
    """
    wid = str(winner["id"])
    stype = winner["strategy_type_id"]
    instrument = winner["instrument_id"]
    params = winner["parameters"]
    boundary = winner.get("discovery_data_end")

    # #1473: any 'edge_rejected' row reaching the scorer IS this winner's one-shot
    # appeal — derived from the row itself, never from a caller-supplied flag, so
    # every entry path (nightly drain, --include-all-statuses, --winner-id) obeys
    # the same rule and no path can re-score a rejection at the lax bar.
    is_appeal = winner.get("edge_status") == "edge_rejected"
    result = {
        "winner_id": wid, "strategy_type": stype, "instrument": instrument,
        "edge_status": None, "reason": None, "oos_expectancy": None,
        "oos_ci_low": None, "oos_trade_count": None, "error": None,
        "is_error_defer": False,
        "is_appeal": is_appeal, "appeal_consumed": False,
        "appeal_ci_confidence": None,
    }

    def _defer(reason, n=0, error=None, is_error=True):
        # An appeal that cannot be computed must NOT fall back to 'discovered' —
        # that would launder a rejection into the un-gated pool. It stays rejected
        # with its appeal unspent.
        result.update(edge_status="edge_rejected" if is_appeal else "discovered",
                      oos_trade_count=n, reason=reason,
                      error=error, is_error_defer=is_error)
        return result

    # Fail-safe: no discovery boundary → cannot define OOS → DEFER (never pass).
    if boundary is None:
        return _defer("defer: NULL discovery_data_end — cannot define OOS boundary")

    # #494 (S8): edge_validate opts into the worst-case adverse-TP fill by default.
    # --tp-optimistic-fill reverts to the legacy TP-optimistic fill — used ONLY to
    # measure the validated-set delta, never as the edge-gate default.
    tp_optimistic = bool(getattr(args, "tp_optimistic_fill", False))
    conservative_tp_fill = not tp_optimistic
    bt = run_full_backtest(stype, instrument, params, slippage_eta, conservative_tp_fill)
    if "error" in bt:
        return _defer(f"defer: {bt['error']}", error=bt["error"])

    try:
        oos_profits, insample_profits, bad_mark = split_oos_insample(bt["trades_df"], boundary)
    except Exception as e:
        return _defer(f"defer: split error: {e}", error=str(e))

    if bad_mark:
        return _defer("defer: non-finite Profit / NaT EntryTime (in-sample or OOS) — fail-safe, never pass",
                      n=len(oos_profits))

    # #1473: the appeal is the SECOND look, so it is paid for with a stricter bar.
    ci_confidence = (getattr(args, "appeal_ci_confidence", DEFAULT_APPEAL_CI_CONFIDENCE)
                     if is_appeal else args.ci_confidence)
    try:
        oos_exp, oos_ci_low, oos_n = compute_expectancy_ci(
            oos_profits, confidence=ci_confidence, n_boot=args.ci_bootstrap, seed=args.ci_seed
        )
    except Exception as e:
        return _defer(f"defer: CI error: {e}", n=len(oos_profits), error=str(e))

    insample_exp = (sum(insample_profits) / len(insample_profits)) if insample_profits else None

    status, reason = decide_edge_verdict(
        oos_exp, oos_ci_low, oos_n, insample_exp, args.min_oos_trades, args.expectancy_bound_frac
    )

    if is_appeal:
        first_n = winner.get("edge_first_oos_n")
        if first_n is None:
            first_n = winner.get("oos_trade_count")
        status, reason, consumed = decide_appeal_outcome(status, reason, oos_n, first_n)
        result.update(appeal_consumed=consumed, appeal_ci_confidence=ci_confidence)
        reason = f"[appeal ci={ci_confidence:g}] {reason}"
    elif status == "edge_rejected" and (winner.get("edge_appeal_count") or 0) >= 1:
        # A winner whose appeal was already SPENT (overturned to edge_validated, then
        # re-scored later by the all-statuses sweep) has no look left. Landing it in
        # plain 'edge_rejected' would claim an appeal it cannot have, and the overturn
        # view would count it in the denominator while matching neither outcome —
        # silently deflating the very rate the kill-switch reads.
        status = EDGE_REJECTED_FINAL
        reason = f"{reason}; appeal already spent — TERMINAL, no look remains"

    # A DEFER that came out of the verdict logic (sub-N / empty-OOS / uncomputable baseline)
    # is a benign data condition, NOT a systemic error.
    result.update(edge_status=status, reason=reason, oos_expectancy=oos_exp,
                  oos_ci_low=oos_ci_low, oos_trade_count=oos_n, is_error_defer=False)
    return result


def validate_winner(db, winner: dict, args, slippage_eta: float) -> dict:
    """Compute the edge verdict for one winner and (unless dry-run) persist it."""
    r = compute_winner_verdict(winner, args, slippage_eta)
    if not args.dry_run:
        persist_result(db, r, dry_run=False)
    return r


def persist_result(db, r: dict, dry_run: bool) -> bool:
    """Persist one computed verdict. Returns True iff a row was written.

    #1473 — a NON-CONSUMING appeal outcome (not ripe, or the re-score DEFERred)
    writes NOTHING. That is load-bearing, not an optimization: the ripeness test is
    ``current OOS n >= 2x the FIRST test's n``, and the first test's n lives in the
    very columns an unconditional write would overwrite. Rewriting them each night
    would raise the target by exactly the amount the evidence grew, so the appeal
    could never become ripe — a receding horizon that no test of the verdict logic
    alone would catch.
    """
    # Defense in depth: every result-dict producer MUST declare whether it is an
    # appeal. A producer that forgets the key would otherwise inherit the falsy
    # default and quietly write a rejected winner back to 'discovered' — the
    # laundering this guard exists to stop. Raising here is contained by the
    # per-winner SAVEPOINT (counted as one error, run continues) and is loud;
    # silently trusting the default is neither.
    if "is_appeal" not in r:
        raise RuntimeError(
            f"edge_validate: verdict for winner {r.get('winner_id')} carries no 'is_appeal' key — "
            f"a result-dict producer skipped the #1473 appeal fields. Refusing to persist a "
            f"verdict whose appeal status is unknown."
        )
    if r.get("appeal_consumed") and not r["is_appeal"]:
        # The appeal UPDATE stamps the counter, so reaching it from a non-appeal
        # verdict would mint a terminal rejection that no stricter-bar re-test ever
        # produced. Only the appeal path may spend an appeal.
        raise RuntimeError(
            f"edge_validate: verdict for winner {r.get('winner_id')} claims appeal_consumed "
            f"without is_appeal — refusing to consume an appeal for a non-appeal verdict."
        )
    if r["is_appeal"] and not r.get("appeal_consumed"):
        return False
    _persist(
        db, r["winner_id"], r["edge_status"], r["oos_expectancy"],
        r["oos_ci_low"], r["oos_trade_count"], dry_run=dry_run,
        appeal_consumed=bool(r.get("appeal_consumed")),
        appeal_ci_confidence=r.get("appeal_ci_confidence"),
    )
    return not dry_run


def _persist(db, wid, status, oos_exp, oos_ci_low, oos_n, dry_run: bool,
             appeal_consumed: bool = False, appeal_ci_confidence: Optional[float] = None):
    """Scoped single-row write of the verdict + OOS metrics. No-op under dry_run.

    edge_validated_at is set ONLY on a pass. A PK-scoped UPDATE must touch exactly one row:
    rc != 1 raises (the mass-write / vanished-winner guard); an unknown rowcount (None — some
    drivers) cannot be verified, so it warns loudly rather than silently trusting the write.

    #1473 appeal write (``appeal_consumed=True``): additionally stamps the appeal
    counter/timestamp and snapshots the FIRST verdict's metrics before this re-score
    overwrites them, so both verdicts survive. Two properties matter:
      * the snapshot uses COALESCE(<first_col>, <current_col>) — the right-hand side
        of an UPDATE reads OLD values, so this captures the pre-appeal numbers and is
        idempotent if a snapshot already exists.
      * the WHERE clause re-asserts ``edge_status='edge_rejected' AND
        edge_appeal_count=0``, so "exactly one appeal" is enforced by the UPDATE
        predicate itself. A second attempt matches zero rows and raises rather than
        silently buying a third look.
    """
    if dry_run or db is None:
        return
    from sqlalchemy import text  # type: ignore

    validated_at = datetime.now().replace(tzinfo=None) if status == "edge_validated" else None
    params = {
        "s": status, "va": validated_at, "e": oos_exp,
        "c": oos_ci_low, "n": oos_n, "wid": wid,
    }
    if appeal_consumed:
        params["aci"] = appeal_ci_confidence
        params["aat"] = datetime.now().replace(tzinfo=None)
        # Record the DECISION, not the current status. edge_status keeps moving (a
        # later all-statuses re-score can re-reject an overturned winner), so an
        # overturn rate inferred from it would silently drift. This column is written
        # once and never revised, so the kill-switch measures what was actually decided.
        params["aout"] = "overturned" if status == "edge_validated" else "upheld"
        sql = """
            UPDATE winners SET
                edge_status               = :s,
                edge_appeal_outcome       = :aout,
                edge_validated_at         = :va,
                oos_expectancy            = :e,
                oos_ci_low                = :c,
                oos_trade_count           = :n,
                edge_appeal_count         = 1,
                edge_appeal_at            = :aat,
                edge_appeal_ci_confidence = :aci,
                edge_first_verdict        = COALESCE(edge_first_verdict, edge_status),
                edge_first_verdict_at     = COALESCE(edge_first_verdict_at, edge_validated_at),
                edge_first_oos_n          = COALESCE(edge_first_oos_n, oos_trade_count),
                edge_first_oos_expectancy = COALESCE(edge_first_oos_expectancy, oos_expectancy),
                edge_first_oos_ci_low     = COALESCE(edge_first_oos_ci_low, oos_ci_low)
            WHERE id = :wid
              AND edge_status = 'edge_rejected'
              AND edge_appeal_count = 0
        """
    else:
        sql = """
            UPDATE winners SET
                edge_status       = :s,
                edge_validated_at = :va,
                oos_expectancy    = :e,
                oos_ci_low        = :c,
                oos_trade_count   = :n
            WHERE id = :wid
        """
    res = db.execute(text(sql), params)
    rc = getattr(res, "rowcount", None)
    if rc is None:
        print(f"⚠ edge_validate: UPDATE on winner {wid} returned unknown rowcount — "
              f"cannot verify single-row write")
    elif rc != 1:
        if appeal_consumed and rc == 0:
            raise RuntimeError(
                f"edge_validate: appeal write on winner {wid} matched 0 rows — the winner is no "
                f"longer 'edge_rejected' with an unspent appeal (concurrent run, or the appeal "
                f"was already consumed). Refusing to grant a second appeal."
            )
        raise RuntimeError(
            f"edge_validate: scoped UPDATE on winner {wid} touched {rc} rows (expected exactly 1)"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Progress sentinel (#573) — wedged-run vs healthy-drain discriminator
# ─────────────────────────────────────────────────────────────────────────────
# edge_validate is a partial-OK backlog drainer: a clean rc=124 timeout is an
# EXPECTED nightly outcome (it banks chunk progress and resumes), so nightly-batch
# classifies it PARTIAL, not a failure (#535). But a WEDGED run (hung in
# preload/compute, deadlocked, crash-looping before the first chunk commits) looks
# IDENTICAL to a healthy drain — both hit the cap and surface rc=124. To tell them
# apart we write the count of winners whose verdict has been COMMITTED this run to a
# sentinel file, incrementally, after each chunk's commit. nightly-batch reads it
# after a clean rc=124: count>0 → healthy drain (PARTIAL); count==0 → WEDGED
# (escalate loudly). The path comes from $EDGE_VALIDATE_PROGRESS_FILE (set by the
# wrapper / exported by nightly-batch); unset → the sentinel is disabled (a manual
# run that doesn't need batch classification is a clean no-op).
def _write_progress(path: Optional[str], n: int) -> None:
    """Atomically write the per-run committed-winner count ``n`` to ``path``.

    Best-effort but LOUD on failure: a silently-unwritten sentinel reads as zero
    progress downstream and would FALSE-escalate an otherwise-healthy drain, so a
    write error must never crash the run (it would convert a banked-progress night
    into a hard failure) yet must be visible in the log. Writes via a temp file +
    os.replace so a concurrent reader never sees a half-written count.
    """
    if not path:
        return
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w") as fh:
            fh.write(f"{n}\n")
        os.replace(tmp, path)
    except Exception as e:
        print(f"⚠ edge_validate: could not write progress sentinel {path} (n={n}): {e} "
              f"— the nightly-batch wedged-run detector may false-escalate this run")


# ─────────────────────────────────────────────────────────────────────────────
# Overturn rate — the #1473 kill-switch measurement
# ─────────────────────────────────────────────────────────────────────────────
def overturn_report_line(decided: int, overturned: int, scope: str,
                         threshold: float = APPEAL_OVERTURN_KILL_SWITCH,
                         min_sample: int = APPEAL_OVERTURN_MIN_SAMPLE):
    """Render one overturn-rate line. Returns ``(line, tripped)``.

    overturn rate = appeals PASSED / appeals DECIDED. Deferred (non-consuming)
    appeals are excluded from BOTH sides — the denominator is decisions, not
    attempts, so an un-ripe backlog cannot dilute the signal toward zero.

    Below ``min_sample`` decisions the ratio is noise: it is still PRINTED (a
    below-floor cohort is never hidden) but never trips the switch. A gate that
    fires under its own sample floor is as wrong as one that fail-opens.
    """
    if decided <= 0:
        return (f"  overturn rate ({scope}): n/a — 0 appeals decided", False)
    rate = overturned / decided
    line = (f"  overturn rate ({scope}): {rate:.1%} ({overturned}/{decided}); "
            f"kill-switch at {threshold:.0%} over >={min_sample} decisions")
    if decided < min_sample:
        return (line + " — below sample floor, not actionable yet", False)
    if rate > threshold:
        return (line + " — THRESHOLD EXCEEDED", True)
    return (line, False)


def _report_overturn_rate(appeal_counts: dict, dry_run: bool) -> None:
    """Print the run-scoped and CUMULATIVE overturn rate + the kill-switch verdict.

    The criterion is a SUSTAINED rate, so the actionable number is the cumulative
    one (read from the edge_appeal_overturn_rate view). Fail-safe: if the view is
    unreadable the run still prints its own numbers rather than dying at the very
    end of an otherwise-good drain.
    """
    run_line, _ = overturn_report_line(
        appeal_counts["decided"], appeal_counts["overturned"], "this run")
    print(run_line)

    if dry_run:
        print("  overturn rate (cumulative): skipped under --dry-run (nothing persisted)")
        return

    try:
        from sqlalchemy import text  # type: ignore
        from src.database.connection import get_db  # type: ignore
        with get_db() as db:
            row = db.execute(text(
                "SELECT appeals_decided, appeals_overturned FROM edge_appeal_overturn_rate"
            )).fetchone()
        decided, overturned = (int(row[0] or 0), int(row[1] or 0)) if row else (0, 0)
    except Exception as e:
        print(f"  ⚠ overturn rate (cumulative): unavailable ({e}) — run-scoped numbers above "
              f"are still valid; query `SELECT * FROM edge_appeal_overturn_rate;` by hand")
        return

    cum_line, tripped = overturn_report_line(decided, overturned, "cumulative")
    print(cum_line)
    if tripped:
        print(f"\n🚨 KILL-SWITCH: L1 appeal overturn rate {overturned}/{decided} "
              f"({overturned / decided:.1%}) exceeds the {APPEAL_OVERTURN_KILL_SWITCH:.0%} "
              f"criterion (#1473). L1's thresholds are rejecting real edges at scale — "
              f"re-derive them, and reopen the remove-the-gate question WITH this data. "
              f"Details: SELECT * FROM edge_appeal_overturn_rate;")


# ─────────────────────────────────────────────────────────────────────────────
# CLI / orchestration
# ─────────────────────────────────────────────────────────────────────────────
APPEAL_COLUMNS = ("edge_appeal_count", "edge_first_oos_n")


def appeal_schema_present(db) -> bool:
    """Are the #1473 appeal columns installed?

    Deliberately DEGRADE-LOUDLY rather than hard-fail: if the code is deployed
    ahead of migrate_2026-08-06_1473_edge_appeal.sql, the nightly 'discovered'
    drain — the load-bearing producer for the whole FT pipeline — must keep
    running. Appeals switch off and the run prints the '🚨 WARNING' marker the
    wrapper already pages on, so a wrong deploy order is visible within one night
    instead of taking the producer down with it.
    """
    from sqlalchemy import text  # type: ignore

    found = db.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'winners' AND column_name = ANY(:cols)"
    ), {"cols": list(APPEAL_COLUMNS)}).fetchall()
    return {row[0] for row in found} == set(APPEAL_COLUMNS)


def filter_appeal_eligible(winners, appeals_enabled: bool = True, now=None,
                           window_days: int = APPEAL_WINDOW_DAYS):
    """Single chokepoint deciding which rejected winners may be re-scored.

    EVERY entry path funnels through here — the nightly drain, the weekly
    --include-all-statuses re-score, and the operator's --winner-id/--strategy-id
    runs — so there is exactly one place where "is a second look allowed?" is
    answered. Enforcing it per-query instead would leave the single-winner paths
    as an unguarded back door into a lax-bar re-score.

    Returns ``(eligible, skipped)`` where skipped is a list of ``(winner, reason)``.
    """
    eligible, skipped = [], []
    for w in winners:
        status = w.get("edge_status")
        if status == EDGE_REJECTED_FINAL:
            skipped.append((w, "terminal 'edge_rejected_final' — appeal already spent, no third look"))
        elif status == "edge_rejected":
            if not appeals_enabled:
                skipped.append((w, "appeals disabled for this run (--no-appeals or missing appeal schema)"))
            elif (w.get("edge_appeal_count") or 0) >= 1:
                skipped.append((w, "appeal already consumed (counter=1) — no third look"))
            elif not appeal_is_due(w.get("created_at"), now, window_days):
                skipped.append((w, f"appeal window not reached (<{window_days}d post-discovery)"))
            else:
                eligible.append(w)
        else:
            eligible.append(w)
    return eligible, skipped


def _load_winners(db, args, appeals_enabled: bool = True):
    from sqlalchemy import text  # type: ignore

    cols = ["id", "strategy_type_id", "instrument_id", "parameters",
            "created_at", "discovery_data_end", "edge_status", "status",
            "apex_potential_score"]
    sel = ("id, strategy_type_id, instrument_id, parameters, created_at, "
           "discovery_data_end, edge_status, status, apex_potential_score")
    if appeals_enabled:
        cols += ["oos_trade_count", "edge_appeal_count", "edge_first_oos_n"]
        sel += ", oos_trade_count, edge_appeal_count, edge_first_oos_n"

    if args.winner_id:
        rows = db.execute(text(f"SELECT {sel} FROM winners WHERE id = :wid"),
                          {"wid": args.winner_id}).fetchall()
    elif args.strategy_id:
        sel_w = ", ".join("w." + c for c in cols)
        rows = db.execute(text(f"""
            SELECT {sel_w}
            FROM winners w JOIN live_strategies ls ON ls.winner_id = w.id
            WHERE ls.id = :sid
        """), {"sid": args.strategy_id}).fetchall()
    else:
        # The 'discovered' drain is unchanged: same predicate, same apex ordering.
        where = "WHERE status != 'archived'"
        if not args.include_all_statuses:
            where += " AND edge_status = 'discovered'"
        else:
            # #1473: a rejected winner is re-scored ONLY through the appeal query
            # below (stricter bar, one shot). Letting the all-statuses sweep pick
            # them up would be a lax-bar back door — resurrect-until-lucky, weekly.
            where += " AND edge_status NOT IN ('edge_rejected', 'edge_rejected_final')"
        rows = db.execute(text(f"""
            SELECT {sel} FROM winners
            {where}
            ORDER BY apex_potential_score DESC NULLS LAST
        """)).fetchall()

    winners = [dict(zip(cols, row)) for row in rows]

    # #1473 appeal batch — appended AFTER the discovered drain and bounded, so a
    # 4k-row backlog can never starve the primary producer inside the shared
    # timeout. Oldest-first: the longest-serving rejections get their look first.
    if appeals_enabled and not args.winner_id and not args.strategy_id and args.appeal_batch_size > 0:
        appeal_rows = db.execute(text(f"""
            SELECT {sel} FROM winners
            WHERE status != 'archived'
              AND edge_status = 'edge_rejected'
              AND edge_appeal_count = 0
              AND created_at <= (now() - make_interval(days => :win))
            ORDER BY created_at ASC
            LIMIT :lim
        """), {"win": args.appeal_window_days, "lim": args.appeal_batch_size}).fetchall()
        winners += [dict(zip(cols, row)) for row in appeal_rows]

    if args.limit:
        winners = winners[: args.limit]
    return winners


def _compute_error_defer(winner: dict, error) -> dict:
    wid = str(winner["id"])
    # #1473 — this is the WORKER-POOL exception path (a crashed child, a broken pool).
    # It builds its own result dict, so it must carry the appeal fields independently:
    # emitting a bare 'discovered' here would DOWNGRADE a rejected winner into the
    # un-gated pool, where the next nightly drain re-scores it at the LAX 0.95 bar —
    # bypassing both the one-shot bound and the stricter-bar rule — and would null the
    # oos_trade_count that the ripeness test falls back on. A compute crash must never
    # be a promotion path.
    is_appeal = winner.get("edge_status") == "edge_rejected"
    return {
        "winner_id": wid,
        "strategy_type": winner.get("strategy_type_id"),
        "instrument": winner.get("instrument_id"),
        "edge_status": "edge_rejected" if is_appeal else "discovered",
        "reason": f"defer: compute exception: {error}",
        "oos_expectancy": None,
        "oos_ci_low": None,
        "oos_trade_count": None,
        "error": str(error),
        "is_appeal": is_appeal,
        "appeal_consumed": False,
        "appeal_ci_confidence": None,
        "is_error_defer": True,
    }


def preload_bars(winners: list[dict]) -> None:
    """Load each distinct instrument once before fork so workers inherit the cache."""
    from src.data.loader import DataLoader  # type: ignore

    symbols = sorted({str(w["instrument_id"]).split(".")[0].upper() for w in winners})
    loader = DataLoader()
    loaded = 0
    for sym in symbols:
        try:
            df = loader.get_data(sym)
            if df is not None and not df.empty:
                loaded += 1
        except Exception as e:
            print(f"  ⚠ preload {sym} failed ({e}) — worker will load on demand")
    try:
        mb = DataLoader.get_cache_stats().get("memory_mb", "?")
    except Exception:
        mb = "?"
    print(f"  preloaded {loaded}/{len(symbols)} instruments into shared cache ({mb} MB)")
    if symbols and loaded == 0:
        print(f"🚨 WARNING: preload loaded 0/{len(symbols)} instruments — "
              f"{len(symbols)} workers will cold-load parquets concurrently "
              f"(the #537 hang class); investigate DataLoader/data paths")


def _prepare_for_fork(winners: list[dict]) -> None:
    from src.database.connection import sync_engine  # type: ignore

    sync_engine.dispose()
    preload_bars(winners)


def _compute_all_winner_verdicts_with_executor(
    winners: list[dict], args, slippage_eta: float, executor, *, broke_out=None
) -> list[dict]:
    """Compute one chunk across the worker pool, placing each result at its INPUT index.

    FAIL-CLOSED on a pool break (#618). If the pool dies (``BrokenProcessPool``), the
    completed pool results are KEPT and every unfilled slot is ERROR-DEFERRED
    (``is_error_defer=True``) in the parent — NEVER recomputed inline. A ``BrokenProcessPool``
    is most often a worker dying, and that death can be a deterministic per-item native
    crash/OOM; recomputing the poison winner INLINE in the parent would re-crash the parent
    (a native segfault is uncatchable by the surrounding ``try/except``) and zero the whole
    live-cron run. Deferred gap items re-score next cron and feed the systemic-break alarm.
    When a break is observed and ``broke_out`` is provided, ``True`` is appended to it so
    ``main()`` can null the (dead) executor and route subsequent chunks down the clean serial
    path — one "degraded to serial" signal, no per-chunk re-warn (#614 fix 1)."""
    n = len(winners)
    results: list = [None] * n
    compute_one = partial(compute_winner_verdict, args=args, slippage_eta=slippage_eta)
    pool_broke = False

    try:
        fut_to_idx = {}
        for i, w in enumerate(winners):
            try:
                fut_to_idx[executor.submit(compute_one, w)] = i
            except BrokenProcessPool:
                pool_broke = True
                break
            except Exception as e:
                results[i] = _compute_error_defer(w, f"worker: {e}")
        for fut in as_completed(fut_to_idx):
            i = fut_to_idx[fut]
            try:
                results[i] = fut.result()
            except BrokenProcessPool:
                pool_broke = True
                break
            except Exception as e:
                results[i] = _compute_error_defer(winners[i], f"worker: {e}")
    except BrokenProcessPool:
        pool_broke = True

    # Fail-closed (#618): keep completed pool results; error-defer every unfilled slot.
    # NEVER inline-recompute a gap item — a deterministic worker-killing input would
    # re-crash the parent and zero the run. Gap items only exist when pool_broke is True.
    if pool_broke:
        print("🚨 WARNING: worker pool broke (BrokenProcessPool) — error-deferring affected "
              "winners (fail-closed, #618); later chunks degrade to single-process")
        if broke_out is not None:
            broke_out.append(True)
        for i, w in enumerate(winners):
            if results[i] is None:
                results[i] = _compute_error_defer(
                    w, "pool_broke: gap item error-deferred (fail-closed, #618)")

    assert all(r is not None for r in results), "compute_all_winner_verdicts: result gap"
    return results


def compute_all_winner_verdicts(
    winners: list[dict], args, slippage_eta: float, workers: int
) -> list[dict]:
    """Compute verdicts in INPUT ORDER, optionally across worker processes."""
    if workers <= 1:
        results = []
        for w in winners:
            try:
                results.append(compute_winner_verdict(w, args, slippage_eta))
            except Exception as e:
                results.append(_compute_error_defer(w, e))
        return results

    eff = max(1, min(workers, os.cpu_count() or 1))
    mp_ctx = multiprocessing.get_context(_MP_START_METHOD)
    # Own the executor lifecycle explicitly (not a `with` block) so a BrokenProcessPool
    # raised on shutdown/teardown can't discard the helper's completed-results-plus-deferred-
    # gaps return value. The helper localizes any break internally (fail-closed, #618); the
    # outer except only catches a break the helper could not localize (e.g. construction) and
    # ALSO error-defers — it never inline-recomputes in the parent.
    executor = ProcessPoolExecutor(max_workers=eff, mp_context=mp_ctx)
    try:
        return _compute_all_winner_verdicts_with_executor(winners, args, slippage_eta, executor)
    except BrokenProcessPool:
        print("🚨 WARNING: worker pool broke (BrokenProcessPool) before any verdict — "
              "error-deferring all winners (fail-closed, #618)")
        results = [_compute_error_defer(w, "pool_broke: error-deferred (fail-closed, #618)")
                   for w in winners]
        assert all(r is not None for r in results), "compute_all_winner_verdicts: result gap"
        return results
    finally:
        try:
            executor.shutdown(wait=True)
        except BrokenProcessPool:
            pass  # broken-pool teardown noise; the break is already handled fail-closed above


def main():
    parser = argparse.ArgumentParser(description="Edge-validated engine — OOS backtest re-score (#486)")
    parser.add_argument("--winner-id", type=str, default=None, help="Single winner UUID")
    parser.add_argument("--strategy-id", type=int, default=None, help="Single live_strategies.id → its winner")
    parser.add_argument("--limit", type=int, default=None, help="Max winners to process")
    parser.add_argument("--include-all-statuses", action="store_true",
                        help="Re-score winners regardless of current edge_status (default: only 'discovered')")
    parser.add_argument("--min-oos-trades", type=int, default=DEFAULT_MIN_OOS_TRADES)
    parser.add_argument("--ci-confidence", type=float, default=DEFAULT_CI_CONFIDENCE)
    parser.add_argument("--ci-bootstrap", type=int, default=DEFAULT_CI_BOOTSTRAP)
    parser.add_argument("--ci-seed", type=int, default=DEFAULT_CI_SEED)
    parser.add_argument("--expectancy-bound-frac", type=float, default=DEFAULT_EXPECTANCY_BOUND_FRAC)
    parser.add_argument("--dry-run", action="store_true", help="Compute verdicts but do NOT write to the DB")
    parser.add_argument("--workers", type=int, default=1, help="Backtest compute worker processes")
    parser.add_argument("--chunk-size", type=int, default=50,
                        help="Winners per compute/persist chunk")
    parser.add_argument("--tp-optimistic-fill", action="store_true",
                        help="Revert to the LEGACY TP-optimistic fill (no slippage on take-profit "
                             "exits). For measuring the #494 validated-set delta ONLY — pair with "
                             "--dry-run. Default is the worst-case adverse-TP fill.")
    # ── #1473 one-shot appeal ────────────────────────────────────────────────
    parser.add_argument("--no-appeals", action="store_true",
                        help="Do not re-score any 'edge_rejected' winner this run (#1473). The "
                             "'discovered' drain is unaffected.")
    parser.add_argument("--appeal-batch-size", type=int, default=DEFAULT_APPEAL_BATCH_SIZE,
                        help="Max appeals admitted per run, oldest-first (0 disables).")
    parser.add_argument("--appeal-window-days", type=int, default=APPEAL_WINDOW_DAYS,
                        help=f"Days post-DISCOVERY before a rejected winner may appeal. May only be "
                             f"RAISED above the pre-registered {APPEAL_WINDOW_DAYS}, never lowered.")
    parser.add_argument("--appeal-ci-confidence", type=float, default=DEFAULT_APPEAL_CI_CONFIDENCE,
                        help="Stricter CI confidence the appeal is decided at (default 0.975 vs "
                             "0.95 for the first test) — the price of the second look.")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.chunk_size < 1:
        parser.error("--chunk-size must be >= 1")
    if args.appeal_batch_size < 0:
        parser.error("--appeal-batch-size must be >= 0")
    if not (0 < args.appeal_ci_confidence < 1):
        parser.error("--appeal-ci-confidence must be in (0, 1)")
    if args.appeal_window_days < APPEAL_WINDOW_DAYS:
        # The window is PRE-REGISTERED. Allowing it to be lowered per-run turns the
        # schedule into a knob an operator can shop for an early appeal with — which
        # is the multiple-comparisons problem the one-shot design exists to prevent.
        # Raising it is strictly more conservative and stays allowed.
        parser.error(
            f"--appeal-window-days ({args.appeal_window_days}) may not be lower than the "
            f"pre-registered {APPEAL_WINDOW_DAYS} days (#1473): the appeal schedule is fixed in "
            f"advance, not tunable per run. Raising it is allowed."
        )
    if args.appeal_ci_confidence <= args.ci_confidence:
        # STRICTLY greater, not merely "not laxer". A second look at the SAME bar is
        # exactly the resurrect-until-lucky multiple-comparisons problem the one-shot
        # design exists to avoid — the stricter threshold IS the price of the re-test,
        # so re-testing at par must be unreachable, not just discouraged.
        parser.error(
            f"--appeal-ci-confidence ({args.appeal_ci_confidence}) must be STRICTLY GREATER than "
            f"--ci-confidence ({args.ci_confidence}): the appeal is a second look and is only "
            f"legitimate at a stricter bar (#1473)."
        )

    slippage_eta = _conservative_slippage_eta()
    tp_fill_mode = "TP-optimistic (legacy)" if args.tp_optimistic_fill else "adverse-TP (conservative)"

    print("=" * 80)
    print(f"EDGE-VALIDATED ENGINE (#486) — conservative fill eta={slippage_eta}, tp_fill={tp_fill_mode}, "
          f"min_oos_trades={max(HARD_MIN_OOS_TRADES, args.min_oos_trades)}, ci={args.ci_confidence}, "
          f"bound_frac={args.expectancy_bound_frac}{'  [DRY-RUN]' if args.dry_run else ''}")
    print("=" * 80)

    # Progress sentinel (#573): reset to 0 BEFORE any DB query / bar preload, so a
    # wedge anywhere from here on (hung loader, deadlocked pool, crash-loop before the
    # first commit) leaves a 0 the nightly-batch classifier reads as WEDGED. Each
    # committed chunk bumps it; a clean rc=124 after real progress reads >0 → PARTIAL.
    progress_file = os.environ.get("EDGE_VALIDATE_PROGRESS_FILE")
    persisted = 0
    _write_progress(progress_file, persisted)

    from src.database.connection import get_db  # type: ignore

    appeals_enabled = not args.no_appeals
    with get_db() as db:
        if appeals_enabled and not appeal_schema_present(db):
            # Degrade loudly (see appeal_schema_present): the wrapper pages on this
            # marker, so a code-before-migration deploy surfaces in one night.
            print("\n🚨 WARNING: #1473 appeal columns are MISSING from `winners` — appeals are "
                  "DISABLED this run and every 'edge_rejected' winner stays frozen. Apply "
                  "scripts/migrate_2026-08-06_1473_edge_appeal.sql, then re-run.\n")
            appeals_enabled = False
        winners = _load_winners(db, args, appeals_enabled=appeals_enabled)

    # ---- winners-query DB session is now CLOSED ----
    # One chokepoint decides every second look, for every entry path (#1473).
    winners, skipped = filter_appeal_eligible(winners, appeals_enabled=appeals_enabled,
                                              window_days=args.appeal_window_days)
    for w, why in skipped:
        print(f"  SKIP {str(w.get('id'))[:8]} [{w.get('edge_status')}]: {why}")

    if not winners:
        print("No winners to process.")
        return

    appeals_admitted = sum(1 for w in winners if w.get("edge_status") == "edge_rejected")
    if appeals_admitted:
        print(f"#1473: {appeals_admitted} appeal(s) admitted (>={args.appeal_window_days}d "
              f"post-discovery, oldest-first, decided at CI {args.appeal_ci_confidence:g}).")

    print(f"Processing {len(winners)} winner(s)...\n")
    counts = {"edge_validated": 0, "edge_rejected": 0, "discovered": 0}
    appeal_counts = {"decided": 0, "overturned": 0, "upheld": 0, "deferred": 0}
    errors = 0
    error_defers = 0
    computed = []
    executor = None
    if args.workers > 1:
        # READ is complete and the winners-query session is closed. Dispose + preload before
        # fork so workers inherit only clean DB state and the shared bar cache.
        _prepare_for_fork(winners)
        eff = max(1, min(args.workers, os.cpu_count() or 1))
        mp_ctx = multiprocessing.get_context(_MP_START_METHOD)
        import gc
        gc.freeze()
        executor = ProcessPoolExecutor(max_workers=eff, mp_context=mp_ctx)

    try:
        for offset in range(0, len(winners), args.chunk_size):
            chunk = winners[offset: offset + args.chunk_size]
            if executor is None:
                chunk_results = compute_all_winner_verdicts(chunk, args, slippage_eta, 1)
            else:
                broke: list = []
                chunk_results = _compute_all_winner_verdicts_with_executor(
                    chunk, args, slippage_eta, executor, broke_out=broke
                )
                if broke:
                    # Pool died mid-run: null the (dead) executor so EVERY later chunk takes
                    # the clean serial path. Without this the dead pool is reused and each
                    # chunk's submit re-raises BrokenProcessPool → re-warns → silently degrades
                    # with no single signal (#614 fix 1). One "degraded to serial" line, then quiet.
                    print("⚠️ worker pool degraded to serial — remaining chunks run single-process")
                    try:
                        executor.shutdown()  # release the dead pool's management thread/queues
                    except Exception:
                        pass
                    executor = None

            # Chunk boundaries depend only on input order + chunk size. Compute completes
            # before this chunk's persist session opens (#533), so a timeout preserves all
            # prior committed chunks.
            for j, r in enumerate(chunk_results, 1):
                i = offset + j
                wid_short = str(r["winner_id"])[:8]
                if r.get("is_error_defer") and str(r.get("reason", "")).startswith("defer: compute exception:"):
                    errors += 1
                    print(f"[{i}/{len(winners)}] {wid_short} ERROR: {r.get('error')}")
                computed.append(r)
                counts[r["edge_status"]] = counts.get(r["edge_status"], 0) + 1
                if r.get("is_appeal"):
                    if not r.get("appeal_consumed"):
                        appeal_counts["deferred"] += 1
                    else:
                        appeal_counts["decided"] += 1
                        if r["edge_status"] == "edge_validated":
                            appeal_counts["overturned"] += 1
                        else:
                            appeal_counts["upheld"] += 1
                if r.get("is_error_defer"):
                    error_defers += 1
                exp = r["oos_expectancy"]
                ci = r["oos_ci_low"]
                exp_s = f"{exp:.3f}" if exp is not None else "—"
                ci_s = f"{ci:.3f}" if ci is not None else "—"
                stype = str(r.get("strategy_type") or "?")
                instrument = str(r.get("instrument") or "?")
                print(f"[{i}/{len(winners)}] {wid_short} {stype:>12} {instrument:<8} "
                      f"-> {r['edge_status']:<14} n={r['oos_trade_count']} exp={exp_s} ci_low={ci_s}")
                print(f"            {r['reason']}")

            if not args.dry_run:
                chunk_committed = 0
                with get_db() as db:
                    for r in chunk_results:
                        try:
                            # SAVEPOINT per winner: a single winner's DB error rolls back ONLY that
                            # winner, keeping the shared transaction usable. Without it, one persist
                            # error poisons the transaction ("current transaction is aborted, commands
                            # ignored ...") so every later winner's execute also fails and the final
                            # commit silently discards the good rows — a partial-loss footgun on data
                            # that gates live promotion.
                            with db.begin_nested():
                                wrote = persist_result(db, r, dry_run=False)
                            if not wrote:
                                # A non-consuming appeal writes nothing by design (#1473) — it is
                                # neither progress nor an error, so it must not inflate the
                                # wedged-run sentinel that classifies a timeout as a healthy drain.
                                continue
                            chunk_committed += 1
                        except Exception as e:
                            print(f"  ERROR: persist {str(r['winner_id'])[:8]} failed: {e}")
                            errors += 1
                            continue

                    try:
                        db.commit()
                    except Exception as e:
                        print(f"  🚨 CRITICAL: edge_validate commit FAILED — 0 of {len(chunk_results)} "
                              f"verdicts in current chunk persisted: {e}")
                        raise
                # Count ONLY winners whose verdict actually persisted (savepoint did not roll
                # back) AND survived the chunk commit — NOT len(chunk_results). A chunk that
                # banks zero real verdicts (every per-winner persist failed yet db.commit didn't
                # raise — a systemic per-row write bug) must read as ZERO progress, else it masks
                # a wedge as a healthy drain — the exact fail-open #573 exists to close (Forge HIGH).
                chunk_progress = chunk_committed
            else:
                # --dry-run: nothing persists, but the compute completed for the whole chunk —
                # count it so a dry-run still reflects forward progress.
                chunk_progress = len(chunk_results)

            # Bump the sentinel so a later rc=124 timeout is read as a healthy drain, not a
            # wedge (#573). A commit failure raises before here, so a poisoned chunk is never
            # counted; a zero-banked chunk contributes 0 and stays WEDGED if nothing else banked.
            persisted += chunk_progress
            _write_progress(progress_file, persisted)
    finally:
        if executor is not None:
            executor.shutdown()

    print("\n" + "=" * 80)
    print(f"SUMMARY{'  [DRY-RUN — no writes]' if args.dry_run else ''}")
    print(f"  edge_validated : {counts.get('edge_validated', 0)}")
    print(f"  edge_rejected  : {counts.get('edge_rejected', 0)}")
    print(f"  edge_rejected_final: {counts.get(EDGE_REJECTED_FINAL, 0)}")
    print(f"  discovered/defer: {counts.get('discovered', 0)}  (of which error/uncomputable defers: {error_defers})")
    print(f"  errors         : {errors}")
    print(f"  appeals decided: {appeal_counts['decided']}  "
          f"(overturned {appeal_counts['overturned']} / upheld {appeal_counts['upheld']}; "
          f"deferred-not-consumed {appeal_counts['deferred']})")
    _report_overturn_rate(appeal_counts, dry_run=args.dry_run)

    # Systemic-break alarm: a config/loader/data bug breaking many winners looks identical
    # to a benign "no OOS data yet" run unless we surface the error-defer rate loudly.
    total = len(winners)
    if total and (error_defers / total) > ERROR_DEFER_ALARM_FRACTION:
        print(f"\n🚨 WARNING: {error_defers}/{total} ({error_defers / total * 100:.0f}%) winners "
              f"DEFERRED due to ERROR/uncomputable marks — exceeds "
              f"{ERROR_DEFER_ALARM_FRACTION * 100:.0f}% threshold. Suspect a systemic break "
              f"(config/loader/data), NOT benign 'no OOS data yet'. Investigate before trusting this run.")
    print("=" * 80)


if __name__ == "__main__":
    main()
