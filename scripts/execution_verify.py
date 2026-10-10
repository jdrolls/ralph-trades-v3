#!/usr/bin/env python3
"""
Per-seat execution-fidelity scorer for issue #487.

Properties
----------
ZERO live-money behavior change: standalone script, NOT wired into any cron,
nothing on a money path reads `execution_status`. Fail-safe: a backtest error or
DB error -> DEFER ('verifying'/skip), NEVER pass. Ground truth = `nt_executions`
(NEVER derived live_strategies columns).

Uncomputable round-trips (single-leg / missing-fill: entry XOR exit price None)
carry no tier-fidelity signal (issue #690/#704 step 2 — the old any-uncomputable->
defer stranded 35 bench seats whose session overlaps the nightly link->verify
window). They are KEPT through pairing: an UNPAIRED uncomputable round-trip counts
toward unmatched_live (overtrading guard, #507 — not masked); a PAIRED one is
BT-sanctioned but unverifiable, so it is excluded from tier scoring
(matched_unscorable) WITHOUT error-deferring the seat. A seat whose paired trades
are MOSTLY unscorable DEFERS via --uncomputable-rate-max. A computable matched T0
still quarantines unchanged — a real per-trade divergence never rides through.
"""

import sys, os, argparse, math, multiprocessing, json
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, date, timedelta
from functools import partial
from typing import Optional
from zoneinfo import ZoneInfo

# #1544: the gate generation this scorer stamps on every verdict it persists. Kept in its own
# stdlib-only module so the re-score tool, the migration test, and the unit tests can read the
# gate identity without importing this multi-worker scorer. Bump rules live in that file.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from execution_gate_version import EXECUTION_GATE_VERSION  # noqa: E402

# Eastern Time — the frame the live executor's SessionConfig gate operates in, and the
# frame the VectorizedBacktester uses for its session-close flatten. _normalize_time_series
# yields naive-UTC EntryTimes, so the #590 session filter localizes UTC -> ET before
# applying the seat's live session window. Module-level so tests can pin it.
ET = ZoneInfo("America/New_York")

# Worker-pool start method = "fork" by design: the parent pre-loads each
# instrument's 1m bars ONCE into DataLoader._global_cache (a class-level dict)
# and then forks, so workers inherit the populated cache copy-on-write and get
# cache hits instead of concurrently loading the same parquets. Fork safety:
# main() closes all DB sessions, disposes the SQLAlchemy pool, and does no
# threaded work before forking, so no held lock / open fd is inherited.
# Module-level so the determinism test can pin it.
_MP_START_METHOD = "fork"


# ═══════════════════════════════════════════════════════════════════════════════
# Constants
# ═══════════════════════════════════════════════════════════════════════════════

# PRD §13 tunable
DEFAULT_WINDOW_DAYS = 10
# PRD §13 tunable (issue #589) — load enough recent evidence for low-frequency faithful
# seats, then verdict over the most-recent N matched trades instead of a fixed calendar slice.
DEFAULT_MATCH_STALENESS_DAYS = 90
# PRD §13 tunable
# Operator decision 2026-07-15: ten independently matched round trips are enough
# to enter the existing regime/session/P&L/fill-drift gates.  This only lowers the
# sample-count floor; T0, regime breadth, overtrading, coverage, realized-P&L and
# adverse-fill gates remain fail-closed.
DEFAULT_MIN_MATCHED = 10
# PRD §13 tunable
HARD_MIN_MATCHED = 2
# PRD §13 tunable
DEFAULT_T1_RATE_THRESHOLD = 0.90
# PRD §13 tunable — regime-diversity floor. RESTORED 1->2 (issue #835, H9): a single-regime
# verdict is a winner's-curse hazard — a sloppy-fill seat can verify on a quiet streak in ONE
# vol regime and regress the moment conditions change. The #507 rationale for lowering to 1 (a
# quiet ~10-day window stays in ONE regime) no longer applies: since #589 the evidence unit is
# the most-recent min_matched pairs loaded over a 90-DAY staleness window, which spans multiple
# regimes almost surely, so requiring 2 is reachable for genuinely-faithful seats. Regime is
# still RECORDED truthfully (real bars, see verify_seat); --min-regimes can override per-run.
# #1095 correction: "reachable almost surely" was FALSE while the classifier used absolute
# std cutoffs — 100% of ZF/ZB/MYM sessions labelled low_vol over 120 days, so 2 regimes was
# unreachable for those roots at ANY window length. Fixed by the per-instrument percentile
# calibration below (REGIME_LOW_VOL_PCTL / REGIME_HIGH_VOL_PCTL). This seat-level floor is a
# DIAGNOSTIC since #1174; the live consumer of regime breadth is archetype_verify's pooled gate.
DEFAULT_MIN_REGIMES = 2
# PRD §13 tunable
DEFAULT_MIN_SESSIONS = 3
# PRD §13 tunable — basis-corrected fidelity band. Widened 4->8 (issue #507): on dora the FAITHFUL
# ES copy-sim seats have residual per-trade deltas (AFTER median-basis correction) of ~1 tick
# median / ~6 ticks p90, with occasional ~9-tick outliers — real copy-execution slippage (copy
# lag), not divergence. A 4-tick band false-failed them (t1_rate 0.62-0.70) while an 8-tick band
# passes the faithful seats (0.87-0.96) AND still fails a genuinely divergent seat whose EXITS
# run 11-37 ticks off (t1_rate 0.36). t1_rate threshold stays 0.90 — the band defines a faithful
# fill, the rate defines how many must be faithful.
DEFAULT_BAND_TICKS = 8
# PRD §13 tunable
DEFAULT_TIMING_TOL_SECS = 180
# #1339: MEASURED physical entry latency — order dispatch + broker round-trip — in
# seconds. Derived from 2,694 provably on-time pairs (executor and backtest agreeing on
# the signal bar, executor `bars_ago=0`): median 11.3s / 8.8s / 10.4s at 60s / 300s /
# 900s entry bars, p90 60.8s fleet-wide. The MEDIAN is flat across a 15x range of bar
# periods — physical latency is not bar-proportional, which is exactly what
# `_expected_entry_lag_secs` (the entry BAR PERIOD) gets wrong. Receipts:
# docs/analysis/1339-residual-entry-offset-attribution.md.
MEASURED_PHYSICAL_ENTRY_LAG_SECS = 60.0
# PRD §13 tunable
ERROR_DEFER_ALARM_FRACTION = 0.25
# PRD §13 tunable (issue #507) — minimum backtest-coverage fraction.
# coverage = matched / (matched + unmatched_bt): the share of the backtest's signals the live
# seat actually executed and we could pair. A backtest signal the live seat never traded
# (unmatched_bt) is a COVERAGE GAP, not an execution divergence — bench copy-sim seats
# structurally execute only a fraction of backtest signals (recent enrollment, copy lag,
# partial sessions). Below this floor the matched sample may be unrepresentative, so the seat
# DEFERS ('verifying'), never quarantines. Set low for the bench's structural partial coverage;
# tuned from the dora full-cohort dry-run (issue #507).
DEFAULT_COVERAGE_MIN = 0.10
# PRD §13 tunable (issue #507) — max unmatched-live rate. unmatched_live = live round-trips with
# NO mutual-nearest backtest counterpart (extra/phantom live trades the backtest never sanctioned,
# OR timing-tolerance pairing artifacts). They are never tier-classified, so they bypass the T0
# divergence check entirely; a seat overtrading far beyond its backtest must NOT silently verify.
# rate = unmatched_live / (matched + unmatched_live); above this floor the seat DEFERS
# ('verifying') — we cannot classify unmapped trades, so DEFER (never quarantine: some are
# timing artifacts, never pass: too much unexplained live activity to trust fidelity). dora
# faithful seats sit at 0.14-0.24, so 0.50 clears them ~2x while catching gross overtrading.
DEFAULT_UNMATCHED_LIVE_RATE_MAX = 0.50
# PRD §13 tunable (issue #690 / #704 step 2) — max UNSCORABLE-PAIRED rate. An uncomputable round-
# trip (single-leg / missing-fill: entry XOR exit price None) carries NO tier-fidelity signal. The
# historical `any(uncomputable) -> defer` short-circuit stuck 35 bench seats permanently in
# 'verifying': a seat whose live session overlaps the nightly batch window (link-roundtrip ->
# exec-verify) always has late-session trades still single-leg at scoring time (their opposite leg
# links on the NEXT night's run), so one transient single-leg round-trip deferred a seat with 40+
# computable ones. Now: uncomputable round-trips are KEPT through pairing — an UNPAIRED one counts
# toward unmatched_live (the #507 overtrading guard, so a real overtrading signal is NOT masked);
# a PAIRED one (BT-sanctioned but unverifiable) is excluded from tier scoring (matched_unscorable),
# never error-deferring the seat. This cap gates the fraction of the seat's PAIRED trades that are
# unscorable: rate = matched_unscorable / (matched + matched_unscorable), scoped to the seat's own
# scored window (NOT the raw 90d load — so old/sibling fills can't dilute a current systematic gap).
# Above it the seat DEFERS (verdict on the scorable minority would be a biased sample). Mirrors the
# #507 coverage_min / unmatched_live_rate_max guards. 0.50 = defer when a seat cannot verify the
# fidelity of more than half the trades the backtest sanctioned.
DEFAULT_UNCOMPUTABLE_RATE_MAX = 0.50

# PRD §10 S9 tunables (issue #736) — realized-P&L fidelity gate. Replaces the #718-validated
# mis-specified t1_rate tick-band gate (which rejected the net-profitable 15m archetypes at
# t1_rate 0.29-0.33 while a band-widen would have graduated the net-negative 5m adverse-selection
# losers). Deps #472/#473 (marking follow-ups) are CLOSED, so the deferral that hardcoded
# pnl_gap=None is satisfied. A seat passes L2 fidelity when t0==0 AND its live net realized P&L
# is positive AND captures at least FIDELITY_FRACTION of the BT-counterfactual edge (volume/
# coverage floors unchanged). t1_rate / T2 are demoted to recorded diagnostics. Realized P&L
# (exit-entry per side) is frame-internal, so the #472/#473 entry-marking/basis offsets — which
# bias slippage MAGNITUDE — do not bias the realized P&L comparison. P&L is accumulated per-
# contract (price-delta x direction, size-normalized) so fractional sim contract sizes do not
# distort the fraction test; the per-instrument point-value multiplier cancels in the ratio and
# is sign-invariant for the live-net-positive floor.
DEFAULT_FIDELITY_FRACTION = 0.70   # live net P&L must be >= this x BT-counterfactual net P&L
DEFAULT_MIN_LIVE_PNL = 0.0         # live net realized P&L must be strictly above this floor

# PRD §10 S9 tunable (issue #835, H9) — P&L-ORTHOGONAL execution-fidelity gate. The #736 realized-
# P&L gate alone is a winner's-curse hazard: a seat with systematically sloppy fills (consistent
# adverse fill drift) still verifies if its matched trades happened to land in a favorable market
# streak, because net P&L is dominated by the market move, not by the fill-vs-model deviation. This
# gate measures the fills DIRECTLY, independent of trade outcome: the MEDIAN SIGNED per-fill delta
# (adverse-oriented, basis-corrected, in ticks) over the scored matched set — one number per fill
# leg (entry, exit). A faithful seat's fills are UNBIASED around the modeled fill (median ~0 ticks),
# even one with wide per-trade slippage NOISE (the #718/#736 15m-archetype case a magnitude/rate
# gate wrongly failed) — the median cancels symmetric noise and only trips on a CENTER that has
# drifted adversely. Basis correction removes the market-frame offset (same correction #507's tick
# band uses), so this measures slippage bias, not a sim/live price-frame offset. A seat whose median
# fill sits beyond ±k ticks adverse (e.g. dora seat 221's 11-37t exits) exec_fails even if net
# profitable. Set to the tick band (a per-fill faithful tolerance); the MEDIAN sitting a full band
# off means the distribution's CENTER is adverse, not just its tails. Fail-CLOSED: exceeding the
# band exec_fails; medians absent (no scored pairs / legacy positional callers) skip the gate.
DEFAULT_MAX_FILL_DELTA_TICKS = float(DEFAULT_BAND_TICKS)   # |median signed per-leg fill delta| ticks

# #1174 (§3c) fill-delta TAIL guard multiplier. The median gate (DEFAULT_MAX_FILL_DELTA_TICKS)
# only catches a drifted CENTER; a seat whose median is clean but whose p95 |per-leg fill delta|
# is a fat adverse tail is still an execution-fidelity break (occasional large slippage the median
# hides). This is the pure-fidelity replacement for the safety the removed #736 realized-P&L gate
# used to provide. p95(|delta|) > TAIL_MULT x band on EITHER leg -> exec_failed. Calibrated to 4.0
# from the #1174 §6 dry-run: the initial 2.0 (p95 threshold 16t) fail-closed on small-N seats where
# p95 ≈ the single worst fill (one outlier/linkage-artifact fill tripped it); 4.0 (32t) keeps the
# genuine fat tails failing (dry-run caught p95 up to 276t) while sparing small-N clean-median seats.
# Absent per-leg samples skip it, mirroring the median gate — never a false pass on missing evidence.
DEFAULT_FILL_DELTA_TAIL_MULT = 4.0

# #1178: min-matched FLOOR on the #9b tail guard. The p95 is outlier-sensitive at small matched-N:
# at matched ~11-20, p95 ≈ the single worst fill, so ONE outlier/linkage-artifact fill trips
# exec_failed even when the median (center) is clean. Below this floor the tail check is a no-op
# (p95 still computed + recorded as a diagnostic; the median gate + coverage/unmatched-live guards
# still apply), so the tail guard only gates once matched is large enough for p95 to describe a
# genuine DISTRIBUTION tail rather than "the worst 1 of 12 fills". This structurally removes the
# small-N sensitivity independent of the multiplier (which trades small-N false-fails against
# large-N sensitivity). 20 chosen from the #1174 §6 dry-run: the small-N tail-fires clustered at
# matched 11-13; a 20-pair floor needs ~2 fills in the top decile before the tail can gate.
DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED = 20

# #1523 (decision 2): is the tail guard CONFOUNDED BY THE CENTRE? The guard is documented as
# catching what the median cannot ("the median gate only catches a drifted CENTER; a seat whose
# median is clean but whose p95 |per-leg fill delta| is a fat adverse tail..."), but it measures a
# magnitude tail around ZERO, not around the seat's own median. #1523 argued that a seat with a
# systematic -84t centre therefore carries |delta| ~ 84 on nearly every pair and blows the 32t
# threshold MECHANICALLY, however tight its true dispersion — i.e. one centre defect trips both
# gates and they are not independent.
#
# THE UNBOUNDED VERSION OF THAT CLAIM IS REFUTED BY GATE ORDERING, and the bound is exact.
# decide_execution_verdict runs the median gate FIRST and RETURNS on breach, so the tail guard is
# only ever reached by a seat whose |median| is already <= max_fill_delta_ticks on BOTH legs. The
# difference between the two measures is bounded by the centre offset:
#
#     | p95(|d|) - p95(|d - median|) | <= |median| <= max_fill_delta_ticks
#
# so the contamination cannot exceed one band (8t) of a 4-band (32t) threshold. A -84t centre never
# reaches the tail guard at all — it exec_fails on the median. The confound is therefore real but
# CAPPED AT 25% OF THE THRESHOLD, not the unbounded mechanism #1523 described, and the class it can
# actually mislabel is narrow: a seat whose median sits near the band edge AND whose centred p95
# lands inside (threshold - |median|, threshold].
#
# MEASURED, that window is empty. On the production fleet (ralph-discovery, 70 seats, 16
# exec_failed) 4 of the 16 breach the MEDIAN gate and never reach the tail at all (seats 736, 772,
# 841, 844 — |median| 8.47 .. 11.51t, precisely the centre defect #1523 believed was reaching the
# tail guard). Of the 12 that do reach it, the SMALLEST breaching p95 is 56.55t against a 32t
# threshold, and the largest |median| anywhere in that cohort is 7.78t — so even the worst case
# re-centres to 48.77t and still fails. Re-centring is consequently NOT the "largest lever" on the
# `verified_seats >= 3` blocker: the entry-tail breaches that dominate the fleet
# (56 / 71 / 107 / 135 / 139 / 147 / 156 / 230 / 237 t) stand against entry medians of
# -0.00 / -1.51 / -0.86 / -1.64 / -2.63 / -0.00 / -4.81 / -5.84 / -2.82 t and survive intact.
#
# The COUNTERFACTUAL confirms it directly: the same 70-seat fleet re-scored with the flag ON
# returns 0 status changes (verified 1, exec_failed 16, verifying 53 — unchanged), and the centred
# measure moves each tail by at most ~4t, in BOTH directions (seat 253 106.47 vs 107.15 zero-
# anchored; seat 255 233.83 vs 229.74; seat 785 63.52 vs 63.00). Re-anchoring is not a one-way
# loosening — for a seat whose deltas straddle its own median it TIGHTENS.
#
# So the centred p95 ships as a RECORDED DIAGNOSTIC on both paths — the claim stays measurable in
# every nightly instead of being settled once by a dry-run — and gating on it is an opt-in flag,
# default OFF, exactly like #1248's and #1524's exclusions. Flipping the default is a calibration
# decision against #1256's labeled corpus (#1246's standing guardrail), never a graduation count.
DEFAULT_FILL_DELTA_TAIL_CENTERED = False

# #1393: min-matched EVIDENCE floor on the median fill-delta gate. Bootstrap measurement on the
# 43-seat labeled corpus found point-median false-fire rates falling from 18.70% at N=10 to 12.40%
# at N=20 while power rises slightly (69.81% -> 71.02%). This deliberately differs from #1178's
# tail-floor no-op: a below-floor median BAND breach DEFERS rather than skips, because skipping the
# median gate would let a 10..19-pair seat reach execution_verified with no fill-delta gate at all.
DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED = 20

# #1248 (M1): BRACKET_FLIP tolerance, in ticks, for matching a realized move against a configured
# bracket leg. The geometry is EXACT on real data — seat 588's ES trend_mtf pair moves +32.00t
# (== tp_ticks) on the backtest side and -31.00t (== -sl_ticks) live, to the tick — so this only
# has to absorb fill rounding, not model error. ±2 ticks per #1244/#1246's worked examples.
DEFAULT_BRACKET_FLIP_TOL_TICKS = 2.0

# #1248 (M1): flip-direction ASYMMETRY diagnostic. A bracket flip is scored per direction:
# BT-hit-TP/live-hit-SL vs BT-hit-SL/live-hit-TP. A SYMMETRIC split is ordinary strategy variance
# (the same bracket resolving either way around a coin-flip edge); a ONE-SIDED split is the
# signature of a real execution defect — live systematically hitting stops where the backtest hits
# targets (e.g. a stop placed at the wrong offset). That asymmetry is therefore worth GATING on.
#
# The threshold is DELIBERATELY UNSET (None => diagnostic recorded, gate inert). #1248's acceptance
# criteria require the number to be "justified from child 2's labeled set rather than invented".
# #1246 shipped that labeled set (43 seats, 1160 pairs) and #1248's own flip-only counterfactual
# (scripts/score_bracket_flip_exclusion.py, docs/forward-testing/
# 1248-bracket-flip-exclusion-counterfactual.md) checked it: only 2 of 43 seats carry enough
# flips (>= DEFAULT_BRACKET_FLIP_ASYMMETRY_MIN_FLIPS below) to say anything, and both are close
# to symmetric — no seat in the corpus demonstrates the one-sided signature this gate exists to
# catch. Every other constant in this gate was eyeballed off a dry-run cohort, which is exactly
# how #1197 reached a confident wrong conclusion. Staying at None with no positive example to
# calibrate against is the honest state; re-score against a future corpus vintage before setting it.
DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX = None
# Minimum flips before the asymmetry ratio means anything (2 flips split 2-0 is not evidence).
# Same small-N discipline as the #1178 tail-guard floor.
DEFAULT_BRACKET_FLIP_ASYMMETRY_MIN_FLIPS = 10

# #1248: the flip diagnostics, named ONCE. `accumulate_window`'s result must survive TWO
# projections before it reaches the fleet print line and the historical report — and a key
# present in the accumulator but missing from either projection arrives as None downstream,
# silently. That gotcha "cost a full #1244 run" (see the #1245 note at the second projection).
# Both projections copy this tuple in a loop, so adding a key here can never desync them.
BRACKET_FLIP_RESULT_KEYS = (
    "bracket_flip_count",
    "bracket_flip_rate",
    "bracket_flip_bt_tp_live_sl",
    "bracket_flip_bt_sl_live_tp",
    "bracket_flip_direction_skew",
    "bracket_flip_unclassifiable_pairs",
    "bracket_flip_candidate_pairs",
    "bracket_flip_excluded",
    # #1523: the wider bracket-OUTCOME divergence population (flips are a subset). Same
    # two-projection hazard as the flip keys above, so they live in the same tuple.
    "bracket_divergent_count",
    "bracket_divergent_rate",
    "bracket_divergent_live_leg_only",
    "bracket_divergence_excluded",
    # #1525: the per-direction basis diagnostics. Same two-projection hazard, same tuple.
    "per_direction_basis_active",
    "per_direction_basis_mixed_sessions",
    "per_direction_basis_groups_used",
    "per_direction_basis_fallback_groups",
    "per_direction_basis_max_split_ticks",
)

# #1525: minimum pairs a single direction must contribute inside one session before that
# direction may carry its OWN basis median. This is NOT hygiene — it closes a fail-OPEN hole.
# `basis` is the band CENTRE, so a direction group of size 1 sets the centre to that pair's own
# entry diff and its scored delta becomes exactly 0.0 by construction: the pair defines the
# reference it is then measured against and passes the band unconditionally. Measured on the
# production bench (1,094 scored pairs, 2026-08-09) the ENTIRE headline improvement #1525
# reported came from groups of size 1-2; at floor >= 3 the centre gain disappears into the
# degrees-of-freedom null (see scripts/score_basis_split_null.py). Below the floor the group
# falls back to the session-wide basis — the deployed behaviour, i.e. fail-closed.
DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS = 3

# regime classifier thresholds (PRD §13 tunables)
REGIME_HIGH_VOL_RET_STD = 0.0015   # std of 1m simple returns above this => high_vol
REGIME_LOW_VOL_RET_STD  = 0.0004   # below this => low_vol
REGIME_TREND_NET_MOVE_FRAC = 0.005 # |net move|/first_price above this => trend, else chop
# #1095: the absolute std cutoffs above are instrument-scale dependent — measured 1m return-std
# p50 spans 5.6e-5 (ZF) to 8.5e-4 (CL), a ~14x range, so a single absolute cutoff pins whole
# instruments into ONE bucket forever and makes the pooled `regimes >= 2` certification gate
# unsatisfiable for them. When a per-instrument baseline is available the classifier calibrates
# against that instrument's own trailing session-std distribution instead. Percentile split
# mirrors the established relative-baseline pattern in scripts/edge_validate.py.
REGIME_LOW_VOL_PCTL = 33              # session std at/below the instrument's p33 => low_vol
REGIME_HIGH_VOL_PCTL = 90             # session std at/above the instrument's p90 => high_vol
# Keep percentile tunables as ints so Python and TypeScript version fingerprints stringify alike.
REGIME_BASELINE_MIN_SESSIONS = 20     # fewer baseline sessions than this => fall back to absolutes
# Deliberately matches the capacity-snapshot / allocator 90-day window and the 90-day evidence
# staleness window in DEFAULT_MIN_REGIMES above, so certifier and allocator derive the same
# cutoffs. A caller-overridden allocator window remains a known residual divergence.
REGIME_BASELINE_DAYS = 90             # trailing calendar-day window used to build the baseline

# #1517: every label classify_session_regime can emit. The set is closed — an unknown literal
# is a producer bug, not new evidence, so the codec below drops it rather than letting it
# inflate a pooled union. `low_vol` doubles as the degradation label (classify_session_regime
# returns it on absent/short/unparseable bars), which is why a degraded seat can only ever
# contribute ONE union member and degradation cannot manufacture regime diversity.
REGIME_LABELS = ("chop", "high_vol", "low_vol", "trend")


def encode_regime_labels(labels) -> Optional[str]:
    """Canonicalize a regime-label set into the persisted `regime_buckets_seen` text form.

    Encoding is a sorted, deduplicated, comma-joined list of REGIME_LABELS members
    ("chop,low_vol"). Returns None for an empty/absent/all-unknown input so a seat that
    produced no classifiable session persists SQL NULL rather than an empty string that a
    consumer could mistake for "zero regimes measured, authoritative".

    Why text and not jsonb (#1517): the value is a <=4-member closed set that every consumer
    unions in Python — no jsonb operator or index is needed. The repo's Postgres write pattern
    is `CAST(:x AS jsonb)`, but that expression evaluates to the INTEGER 0 under SQLite
    (verified: `SELECT CAST('["a"]' AS jsonb)` -> 0, because `jsonb` carries NUMERIC affinity),
    and archetype_verify._insert_shadow_rows is exercised by a hermetic in-memory SQLite
    DB-path test. Dialect-sniffing was explicitly rejected in archetype_verify._load_lifetime_evidence
    (Session.bind can raise, and the raise is swallowed into a silent evidence-disabling WARN),
    so one dialect-identical `text` column beats two code paths.
    """
    try:
        allowed = set(REGIME_LABELS)
        seen = {str(label) for label in (labels or []) if str(label) in allowed}
        return ",".join(sorted(seen)) if seen else None
    except Exception:
        return None


def decode_regime_labels(encoded) -> set:
    """Parse the persisted `regime_buckets_seen` text form back into a label set.

    Tolerant by construction: unknown members, whitespace, empty segments and non-string
    input all degrade to "contributes nothing", never to an exception. A seat with no
    persisted labels therefore contributes zero union members, which is what keeps the
    #1517 union from loosening the gate retroactively for pre-migration evidence.
    Also accepts an already-decoded list/tuple/set so callers can pass either form.
    """
    try:
        if encoded is None:
            return set()
        allowed = set(REGIME_LABELS)
        if isinstance(encoded, (list, tuple, set, frozenset)):
            return {str(item).strip() for item in encoded if str(item).strip() in allowed}
        return {part.strip() for part in str(encoded).split(",") if part.strip() in allowed}
    except Exception:
        return set()


# ═══════════════════════════════════════════════════════════════════════════════
# Lazy sibling imports
# ═══════════════════════════════════════════════════════════════════════════════

def _import_edge_validate():
    import importlib, sys, os
    sd = os.path.join(os.path.dirname(os.path.abspath(__file__)))
    if sd not in sys.path:
        sys.path.insert(0, sd)
    return importlib.import_module("edge_validate")


def _import_post_market_audit():
    import importlib, sys, os
    sd = os.path.join(os.path.dirname(os.path.abspath(__file__)))
    if sd not in sys.path:
        sys.path.insert(0, sd)
    return importlib.import_module("post_market_audit")


def _import_archetype_verify():
    import importlib, sys, os
    sd = os.path.join(os.path.dirname(os.path.abspath(__file__)))
    if sd not in sys.path:
        sys.path.insert(0, sd)
    return importlib.import_module("archetype_verify")


# ═══════════════════════════════════════════════════════════════════════════════
# Pure logic
# ═══════════════════════════════════════════════════════════════════════════════

def _is_finite_number(value):
    try:
        return value is not None and math.isfinite(float(value))
    except Exception:
        return False


def _entry_model_baseline_mismatch(session_entry_model, evidence_entry_model) -> bool:
    """Return whether persisted execution evidence belongs to another entry model.

    NULL evidence names no completed counterfactual and is therefore eligible for its
    first verification.  Any non-NULL disagreement must DEFER before scoring: passing
    or failing it against a mixed baseline would both be false claims.
    """
    return evidence_entry_model is not None and evidence_entry_model != session_entry_model


def _norm_side(side) -> str:
    """Normalize a fill/action side onto the buy/sell axis (issue #505).

    `nt_executions.side` is recorded as Long/Short (NT vocabulary) on the prod schema,
    while the scorer derives a Buy/Sell action from the position quantity sign. A long
    fill IS a buy and a short fill IS a sell, so both vocabularies must collapse to the
    same axis or the open/close legs never match and every round-trip reads uncomputable.
    Accepts Buy/Sell directly too, so a future schema change to NT-style Buy/Sell sides
    keeps working. Unknown values pass through lowercased (still fail-safe: a non
    buy/sell token simply won't match either leg -> None -> DEFER, never a false pass).
    """
    s = str(side).strip().lower() if side is not None else ""
    if s in ("buy", "long", "b"):
        return "buy"
    if s in ("sell", "short", "s"):
        return "sell"
    return s


def _expected_contract_qty(contract_size) -> int:
    """Resolve a seat's `contract_size` to the integer contract quantity the executor trades.

    Mirrors engine/src/live/executor.py: a sub-1.0 contract_size routes to the MINI
    instrument at `int(round(contract_size * 10))` contracts (executor.py:715); otherwise
    the quantity is `int(contract_size)` (executor.py:1736). Floored at 1.

    This is the size baseline for the divergence-tier check: the backtest counterfactual is
    size-agnostic (unit size 1), so a literal `1` would false-quarantine every contract_size>1
    (or sub-1.0 mini) seat. The strategy's intended contract count is this resolved quantity,
    so a live round-trip whose size differs from it is the genuine "wrong size" T0.
    """
    try:
        cs = float(contract_size if contract_size is not None else 1.0)
    except Exception:
        return 1
    if not math.isfinite(cs) or cs <= 0:
        return 1
    if cs < 1.0:
        return max(int(round(cs * 10)), 1)
    return max(int(cs), 1)


def _bar_period_secs(base_timeframe) -> float:
    """#566: entry bar period in seconds for a strategy's base_timeframe.

    The backtest enters at the next bar's OPEN, so the idealized BT entry and the live
    wall-clock fill are separated by ~one entry-bar period; this is the expected directional
    lag fed to the match window / timing tier so the same trade pairs (matched_trades>0)
    instead of stranding coarse-bar seats at 0 (#566). Accepts the usual shorthands
    ('1m','5m','15m','1h','4h'); falls back to '1m' (60s) for a missing/unparsable value,
    mirroring the strategies' own `params.get("base_timeframe", "1m")` default. Returning a
    POSITIVE finite seconds value is required — a 0/None here would silently revert to the
    pre-#566 raw-gap behaviour and re-strand the cohort.
    """
    tf = (str(base_timeframe).strip().lower() if base_timeframe is not None else "1m") or "1m"
    units = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    suffix = tf[-1]
    if suffix in units:
        try:
            n = float(tf[:-1])
            if math.isfinite(n) and n > 0:
                return n * units[suffix]
        except (ValueError, TypeError):
            pass
    return 60.0  # default 1m


def _lag_interval_distance(delta_secs, expected_lag_secs):
    """#566: distance from a signed (live − bt) delta to the expected fill interval
    [0, expected_lag_secs]. The live fill lands anywhere from ~0 (fast) to ~one entry bar
    after the BT's idealized next-bar-open stamp, so the on-time window is ASYMMETRIC
    [bt − tol, bt + lag + tol] — recentering on +lag orphans fast fills (Forge CRITICAL,
    PR #717). Returns 0 inside the interval, the signed overshoot outside it. lag=0.0 →
    abs(delta). #1339 caps the lag-price-move CREDIT at `_physical_entry_lag_secs`; #1323 step 2
    scores the TIER TIMING judgment against that same envelope. This arithmetic is unchanged —
    the split lives in what each CALLER passes as `expected_lag_secs` (pairing: the bar period,
    so a late execution still pairs; tier timing: the measured physical envelope, because this
    distance is FLAT across the whole `[0, expected_lag]` plateau and a bar-wide width therefore
    scores a full-bar-late entry as on-time). KEEP IN SYNC with
    post_market_audit._lag_interval_distance.
    """
    if delta_secs < 0.0:
        return -delta_secs
    if delta_secs > expected_lag_secs:
        return delta_secs - expected_lag_secs
    return 0.0


BT_ENTRY_NEXT_BAR_OPEN = "next_bar_open"


def _backtest_entry_semantic(strategy_type_id, params) -> str:
    """Return the vectorized backtest's sole entry-fill semantic.

    Issue #1359 deliberately removed the lag-adjusted entry model because
    `engine/src/backtest/vectorized.py` has exactly one fill behavior:
    `opens[i + entry_offset]`, the next bar's open. If vectorized.py gains a genuine
    signal-close fill mode, re-derive an entry-lag model deliberately; do not resurrect
    the removed implementation from git.
    """
    # Kept strategy-shaped so a future real semantic split has an explicit tripwire seam.
    return BT_ENTRY_NEXT_BAR_OPEN


def _expected_entry_lag_secs(strategy_type_id, params) -> float:
    """#566: the strategy's ENTRY bar period (seconds) — the PAIRING window width.

    #1323 step 2 corrects this function's premise without changing its return. The original
    docstring claimed "the live fill lands ~one ENTRY bar after the backtest's idealized
    next-bar-open stamp". That is REFUTED: #1339 measured 2,694 provably on-time pairs at
    11.3 / 8.8 / 10.4s median for 60 / 300 / 900s entry bars — flat, ~10s, not bar-proportional
    (`MEASURED_PHYSICAL_ENTRY_LAG_SECS`; see docs/analysis/1339-residual-entry-offset-attribution.md).

    The bar period is nevertheless the CORRECT width for what this value still feeds: the
    mutual-nearest PAIRING window. A genuinely one-bar-late execution is real slippage and must
    still pair, or it vanishes into `unmatched_live` — converting a visible divergence into a
    silent one, the exact failure mode #1323 exists to prevent. What the bar period must NOT
    size is the on-time TIMING judgment (`classify_trade_tier`) or the lag-price-move CREDIT
    (`_physical_entry_lag_secs`, #1339); both now take the measured physical envelope instead.

    The bar the strategy actually ENTERS on is resolved differently per strategy shape and is
    NOT always `base_timeframe`:

      * Multi-timeframe strategies (required_timeframes has >1 entry, e.g. trend_mtf ["1m","15m"])
        enter on their FINEST declared timeframe (1m); their `base_timeframe` param names the
        higher trend-FILTER tf (15m) and would massively over-shift the window — the #566 BUILD's
        first cut used it and re-stranded trend_mtf at matched=3.
      * Single-timeframe strategies (required_timeframes == ["1m"]) resample the 1m feed to their
        `base_timeframe` param and enter THERE (stoch_pop / donchian: base_timeframe 5m → ~5min
        lag). For these the param IS the entry bar; the BT EntryTimes themselves sit on the finer
        feed grid, so inferring the bar from EntryTime alignment understates the lag (stoch_pop's
        5m signal bar reads as 1m → window under-shifts → re-strands). Hence the param, not the
        grid, is authoritative here.

    Fail-safe: any registry/import error falls back to the base_timeframe param (then the 1m floor
    in _bar_period_secs). Always returns a POSITIVE finite seconds value.
    """
    base_tf = params.get("base_timeframe") if isinstance(params, dict) else None
    try:
        from src.strategies import get_strategy  # type: ignore
        strat = get_strategy(strategy_type_id)
        req = [tf for tf in (getattr(strat, "required_timeframes", None) or []) if tf]
        if len(req) > 1:
            return min(_bar_period_secs(tf) for tf in req)
    except (ImportError, KeyError, AttributeError, TypeError, ValueError) as exc:
        # Registry lookup failed — fall back to the base_timeframe param (a sane positive
        # value; never 0/None, so no raw-gap revert). LOUD because a get_strategy regression
        # would otherwise SILENTLY down-shift a multi-tf seat to its (coarser) trend-filter
        # tf and re-strand it at matched=0 with no signal (review LOW, PR #717).
        print(f"WARN: #566 _expected_entry_lag_secs registry lookup failed for "
              f"strategy_type_id={strategy_type_id!r}: {exc} — falling back to base_timeframe={base_tf!r}")
    return _bar_period_secs(base_tf)


def _physical_entry_lag_secs(entry_bar_secs) -> float:
    """#1339: the measured on-time entry envelope — how late a fill may be before it stops
    being ordinary dispatch latency. Two consumers: the ceiling on how much market drift a
    live fill may be CREDITED for (#1339), and the interval the T1/T2 timing judgment is
    scored against (#1323 step 2).

    `_expected_entry_lag_secs` returns the entry BAR PERIOD, which is the right width for
    the PAIRING window (a genuinely one-bar-late execution must still pair, or it vanishes
    into unmatched_live). It is the wrong width for either consumer here: crediting a whole
    extra bar of drift makes a bar-late fill score as ~0 slippage, and judging timing over a
    whole bar makes that same fill score `timing_ok` and ride through as T1.

    Capped at HALF the entry bar so the credit can never absorb a whole bar's drift at any
    timeframe. At 1m the two populations genuinely overlap (on-time p95 51.8s vs one-bar
    60s), so a 1m seat's cap is 30s and some on-time-but-slow dispatch is counted late; that
    is honest — magnitude cannot separate them at 1m.
    """
    try:
        entry_bar_secs = float(entry_bar_secs)
    except (TypeError, ValueError):
        return MEASURED_PHYSICAL_ENTRY_LAG_SECS
    if not math.isfinite(entry_bar_secs) or entry_bar_secs <= 0.0:
        return MEASURED_PHYSICAL_ENTRY_LAG_SECS
    return min(MEASURED_PHYSICAL_ENTRY_LAG_SECS, 0.5 * entry_bar_secs)


def classify_trade_tier(bt_trade, live_trade, band_ticks, tick_size, basis, timing_tol_secs,
                        expected_lag_secs=0.0, timing_lag_secs=None) -> str:
    """
    Classify a matched backtest/live trade pair as T0, T1, T2, or DEFER.

    #1323 step 2: `expected_lag_secs` (the entry BAR PERIOD) is the PAIRING window width and
    must stay bar-wide — a genuinely one-bar-late execution has to pair, or it disappears into
    `unmatched_live` instead of being reported. It is the WRONG width for the on-time TIMING
    judgment: it makes `_lag_interval_distance` flat across the entire `[0, one bar]` plateau,
    so a full-bar-late entry scores `timing_ok` and rides through as T1 (#1339 named this as
    the live masking mechanism and deliberately left it for this step). `timing_lag_secs`
    supplies the separate, MEASURED physical envelope for that judgment. None → falls back to
    `expected_lag_secs`, byte-identical to the pre-#1323-step-2 behaviour.
    """
    try:
        bt_entry = bt_trade.get("entry_price")
        bt_exit = bt_trade.get("exit_price")
        live_entry = live_trade.get("entry_price")
        live_exit = live_trade.get("exit_price")
        bt_time = bt_trade.get("entry_time_s")
        live_time = live_trade.get("opened_at_s")

        for value in (bt_entry, bt_exit, live_entry, live_exit, bt_time, live_time):
            if not _is_finite_number(value):
                return "DEFER"

        if bt_trade.get("action") != live_trade.get("action"):
            return "T0"
        # Size fidelity is the one axis that is NOT account-agnostic: the same winner runs a
        # different contract_size per prop account (a micro bench seat vs a full live seat).
        # In CROSS-SEAT mode (#666) each live round-trip carries `expected_size` = the configured
        # size of ITS source seat, so a sibling correctly trading its own configured size is NOT
        # false-flagged T0 against the current seat's size. When `expected_size` is absent
        # (single-seat path) fall back to bt_trade["size"] (= the current seat's expected_qty) so
        # behaviour is byte-identical. Either way a seat trading the WRONG size for its own config
        # still trips T0 — "a T0 never rides through".
        live_expected = live_trade.get("expected_size")
        size_baseline = live_expected if live_expected is not None else bt_trade.get("size")
        if int(live_trade.get("size")) != int(size_baseline):
            return "T0"

        # #566: the live fill lands anywhere in [0, expected_lag] AFTER the backtest's
        # idealized next-bar-open stamp (a fast fill near the bar edge OR up to one entry
        # bar later). On-time means inside that expected interval (± tol), an ASYMMETRIC
        # window — score the distance to [0, expected_lag], not a recentered residual, so a
        # FAST fill is still T1 (recentering would wrongly drop it to T2). A genuinely
        # mis-timed entry (outside the interval ± tol) still fails to T2. The entry/exit
        # price band below independently scores real slippage, so timing leniency over the
        # bar window never masks a price divergence. lag=0.0 → abs(gap), pre-#566 behaviour.
        #
        # #1323 step 2: the interval scored here is the MEASURED physical envelope, not the
        # bar-wide pairing window. #1339 measured the on-time population at ~10s median /
        # 60.8s p90, FLAT across 60s/300s/900s entry bars — physical latency is not
        # bar-proportional. Judging timing against one whole bar meant a +270s entry on a 5m
        # seat (and a +870s entry on a 15m seat) scored on-time.
        _timing_lag = (float(expected_lag_secs) if timing_lag_secs is None
                       else float(timing_lag_secs))
        timing_ok = _lag_interval_distance(float(live_time) - float(bt_time),
                                           _timing_lag) <= float(timing_tol_secs)
        band = float(band_ticks) * float(tick_size)
        entry_ok = abs((float(live_entry) - float(basis)) - float(bt_entry)) <= band
        exit_ok = abs((float(live_exit) - float(basis)) - float(bt_exit)) <= band

        if timing_ok and entry_ok and exit_ok:
            return "T1"
        return "T2"
    except Exception:
        return "DEFER"


def session_return_std(closes) -> float | None:
    """Population std of 1m simple returns for one session. None when uncomputable."""
    try:
        finite_closes = [float(c) for c in closes if _is_finite_number(c)]
        if len(finite_closes) < 2:
            return None
        rets = [
            (finite_closes[i] - finite_closes[i - 1]) / finite_closes[i - 1]
            for i in range(1, len(finite_closes)) if finite_closes[i - 1] != 0
        ]
        if not rets:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var) if var >= 0 else None
    except Exception:
        return None


def classify_session_regime(session_bars, baseline_stds=None) -> str:
    """
    Classify a session as trend, chop, high_vol, or low_vol.

    Future bucket: news. Do not fake it until the event calendar is wired in.
    """
    try:
        if not session_bars or len(session_bars) < 2:
            return "low_vol"

        closes = []
        for c in session_bars:
            if _is_finite_number(c):
                closes.append(float(c))
        if len(closes) < 2:
            return "low_vol"

        std = session_return_std(closes)
        if std is None:
            return "low_vol"

        net_move_frac = abs(closes[-1] - closes[0]) / closes[0] if closes[0] else 0.0
        baseline = []
        try:
            baseline = [float(value) for value in baseline_stds
                        if _is_finite_number(value) and float(value) > 0]
        except Exception:
            baseline = []
        if len(baseline) >= REGIME_BASELINE_MIN_SESSIONS:
            low_cut = _percentile(baseline, REGIME_LOW_VOL_PCTL)
            high_cut = _percentile(baseline, REGIME_HIGH_VOL_PCTL)
            if high_cut <= low_cut:
                low_cut = REGIME_LOW_VOL_RET_STD
                high_cut = REGIME_HIGH_VOL_RET_STD
        else:
            low_cut = REGIME_LOW_VOL_RET_STD
            high_cut = REGIME_HIGH_VOL_RET_STD

        if std >= high_cut:
            return "high_vol"
        elif std <= low_cut:
            return "low_vol"
        elif net_move_frac >= REGIME_TREND_NET_MOVE_FRAC:
            return "trend"
        else:
            return "chop"
    except Exception:
        return "low_vol"


def regime_classification_is_measured(session_bars) -> bool:
    """True when classify_session_regime MEASURED a regime rather than degrading to `low_vol`.

    #1517: classify_session_regime returns the literal `low_vol` on absent, too-short, or
    unparseable bars — indistinguishable from a genuinely quiet session. That is harmless
    for the seat-level COUNT (a degraded seat still reports 1), but it is NOT harmless for
    the pooled UNION: a seat whose parquet bars failed to load would donate `low_vol` as the
    second regime next to another seat's real `high_vol`, and the archetype would certify on
    "we could not read one seat's bars" as its regime diversity.

    So the union is fed only by MEASURED labels. The count keeps every classification, which
    preserves the max() floor and therefore monotonicity — this filter can only ever withhold
    breadth, never invent it.

    Mirrors classify_session_regime's own degradation preconditions and reuses the same two
    primitives so the pair cannot drift apart on a threshold change. The paired test asserts
    over a bar-shape corpus that `not measured` always implies the classifier degraded.
    """
    try:
        if not session_bars or len(session_bars) < 2:
            return False
        closes = [float(c) for c in session_bars if _is_finite_number(c)]
        if len(closes) < 2:
            return False
        return session_return_std(closes) is not None
    except Exception:
        return False


def _median(values):
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def _percentile(values, pct):
    """#1174 (§3c): linear-interpolated percentile over `values` (need NOT be pre-sorted).

    Returns 0.0 on an empty input (mirrors _median), so an absent per-leg sample yields a
    p95 of 0.0 which never trips the tail guard — the gate is skipped upstream on absent
    medians anyway, so this is belt-and-suspenders against a false fail on missing evidence.
    """
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * (float(pct) / 100.0)
    lo = int(math.floor(k))
    hi = min(lo + 1, len(vals) - 1)
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def _pair_parts(pair):
    if isinstance(pair, dict):
        return pair.get("bt_trade"), pair.get("live_trade")
    return pair[0], pair[1]


def _bt_direction_key(bt_trade):
    """#1525: 'L'/'S' for the BACKTEST side's direction, or None when it cannot be read.

    Mirrors the `_bt_dir` predicate in the scoring loop exactly, so a pair can never be
    GROUPED under one direction and then SCORED as the other.

    Returns None rather than raising. `_pair_parts` yields None for a dict pair missing its
    `bt_trade` key and arbitrary objects for the 2-tuple shape the engine test-suite still
    passes; on the deployed path such a pair reaches `classify_trade_tier`, which catches and
    DEFERs it. A basis lookup runs BEFORE that, so an unguarded `.get` here would turn a
    deferred seat into a crashed run.
    """
    try:
        return "L" if bt_trade.get("action") in ("Buy", "Long") else "S"
    except Exception:
        return None


def _pair_sort_epoch(pair):
    """Sort key timestamp for the #589 rolling recent-N matched slice.

    Prefer the live open epoch because promotion fidelity is keyed to real execution
    chronology; fall back to the BT entry epoch if the live epoch is missing. If both
    are absent/non-finite, sort as oldest so malformed timestamps cannot displace newer
    computable pairs into the verdict slice. If such a pair is still selected because the
    sample is sparse, classify_trade_tier fail-safes to DEFER on the missing timestamp.
    """
    bt_trade, live_trade = _pair_parts(pair)
    live_epoch = live_trade.get("opened_at_s") if isinstance(live_trade, dict) else None
    if _is_finite_number(live_epoch):
        return float(live_epoch)
    bt_epoch = bt_trade.get("entry_time_s") if isinstance(bt_trade, dict) else None
    if _is_finite_number(bt_epoch):
        return float(bt_epoch)
    return float("-inf")


def _session_date_value(value):
    if value is None:
        return None
    try:
        return value.date() if hasattr(value, "date") else value
    except Exception:
        return None


def _build_session_pairs(bt_entries_day, bt_trades_day, live_trades_day, mapped_bt, mapped_live):
    """Pair mapped BT entries to mapped live round-trips, consuming each live index ONCE.

    `_map_bt_to_live` returns mutual-nearest sets but not the i→j correspondence; we
    re-derive nearest-by-time within the mapped sets. Critically, each live index is removed
    from the available pool once paired (F2) — without this a single live trade pairs to
    multiple same-direction BT entries and inflates matched/T1/T2, corrupting t1_rate and the
    min-matched gate. Returns a list of {bt_trade, live_trade} dicts (no fabricated P&L — F3).
    """
    pairs = []
    available_live = set(mapped_live)
    for bt_idx in sorted(mapped_bt):
        if bt_idx >= len(bt_trades_day) or bt_idx >= len(bt_entries_day):
            continue
        bt_entry = bt_entries_day[bt_idx]
        ba = _epoch_seconds(bt_entry.get("time"))
        best_live_idx = None
        best_delta = None
        for live_idx in available_live:
            if live_idx >= len(live_trades_day):
                continue
            live_trade = live_trades_day[live_idx]
            if live_trade.get("action") != bt_entry.get("action"):
                continue
            la = _epoch_seconds(live_trade.get("opened_at"))
            if la is None or ba is None:
                continue
            delta = abs(la - ba)
            if best_delta is None or delta < best_delta:
                best_delta = delta
                best_live_idx = live_idx
        if best_live_idx is None:
            continue
        available_live.discard(best_live_idx)
        live_src = live_trades_day[best_live_idx]
        pairs.append({
            "bt_trade": bt_trades_day[bt_idx],
            "live_trade": {
                "action": live_src.get("action"),
                "size": live_src.get("size"),
                # #666: thread the source seat's configured size so classify_trade_tier scores
                # size fidelity against the seat the fill actually belongs to (None in single-seat
                # mode -> classify falls back to bt_trade["size"], byte-identical).
                "expected_size": live_src.get("expected_size"),
                "entry_price": live_src.get("entry_price"),
                "exit_price": live_src.get("exit_price"),
                "opened_at_s": _epoch_seconds(live_src.get("opened_at")),
                # #1247: which physical exit order filled selects the exit reference model
                # from evidence, never from which per-pair number is more lenient.
                "exit_model": live_src.get("exit_model"),
                # #690: thread the single-leg flag so accumulate_window can EXCLUDE a paired-but-
                # uncomputable round-trip from tier scoring (it has no entry XOR exit price -> not
                # classifiable) without error-deferring the seat. Its BT partner stays "covered"
                # (not unmatched_bt — the seat DID trade there); an UNPAIRED uncomputable round-trip
                # never reaches here and correctly counts toward unmatched_live (overtrading).
                "uncomputable": bool(live_src.get("uncomputable")),
            },
        })
    return pairs


# #1265: the exit seam remains the one place that selects a gated exit delta. The entry
# leg has one model after #1359, so its raw delta is appended directly.
def select_gated_exit_delta(raw_delta, adjusted_delta, *, evidence_based=False,
                            exit_model=None):
    """Select the exit fill-delta value consumed by the execution-fidelity gate.

    #1247: which physical model applies is RECOVERABLE from order identity, so it is read
    rather than guessed. `exit_model` comes from :func:`_resolve_exit_model`:

    * "bracket"  — the exit fill's order_id matched the position's stop/take-profit order.
      NT ATM offsets anchor to the ACTUAL entry fill, so the exit mechanically inherits the
      entry drift and the ANCHORED reference is physically correct.
    * anything else (including "unresolved") — the ABSOLUTE reference, which grants NO
      slack. Fail-closed: unresolved identity must never buy bracket leniency.

    With evidence_based off this is the pre-#1247 min-abs mixture, byte-for-byte.
    """
    if evidence_based:
        return adjusted_delta if exit_model == "bracket" else raw_delta
    return min((raw_delta, adjusted_delta), key=abs)
def _bracket_ticks_from_params(params):
    """#1248: pull (sl_ticks, tp_ticks) out of a winner's `parameters` blob.

    Returns (None, None) unless BOTH are present, finite and > 0 — a half-configured bracket
    cannot classify a leg, and a zero/negative offset is not a bracket. The caller treats a
    None pair as "classifier is a no-op for this seat" and COUNTS the skipped pairs; absent
    parameters are never silently read as "not a flip and therefore fine" (#1248 AC 8).
    """
    if not isinstance(params, dict):
        return (None, None)
    out = []
    for key in ("sl_ticks", "tp_ticks"):
        val = params.get(key)
        if not _is_finite_number(val) or float(val) <= 0.0:
            return (None, None)
        out.append(float(val))
    return (out[0], out[1])


def _bracket_leg(move_ticks, sl_ticks, tp_ticks, tol_ticks):
    """#1248: which configured bracket leg does a realized directional move correspond to?

    `move_ticks` is signed in the TRADE's direction (positive = the trade went the way it was
    taken). A take-profit exit lands at +tp_ticks; a stop-loss exit lands at -sl_ticks. Anything
    else (a session flatten, a signal exit, a partial) is OTHER and never participates in a flip.
    """
    if not _is_finite_number(move_ticks):
        return "OTHER"
    m = float(move_ticks)
    if abs(m - float(tp_ticks)) <= float(tol_ticks):
        return "TP"
    if abs(m + float(sl_ticks)) <= float(tol_ticks):
        return "SL"
    return "OTHER"


def classify_bracket_flip(bt_entry, bt_exit, live_entry, live_exit, bt_dir, tick_size,
                          sl_ticks, tp_ticks, tol_ticks=DEFAULT_BRACKET_FLIP_TOL_TICKS):
    """#1248 (M1): did the backtest and the live trade resolve OPPOSITE legs of the same bracket?

    The exit fill-delta conflates two different things:

      1. FILL-PRICE SLIPPAGE — live exit price vs backtest exit price for the SAME exit event.
         This is what the fidelity gate intends to measure.
      2. BRACKET-OUTCOME DIVERGENCE — live and backtest resolving opposite legs of the same
         bracket (one hit take-profit, the other hit stop-loss). Nothing was slipped; the trade
         went the other way.

    Case 2 was being scored as case 1, and it is STRUCTURAL, not incidental: a flip ALWAYS
    produces |exit delta| ~ tp_ticks + sl_ticks, so any seat whose bracket legs sum above the
    tail threshold (4.0 x 8 = 32 ticks) breaches on EVERY single flip regardless of fill quality
    — and every one of #1244's ten seats has a bracket sum above it (ES 63 ... NQ 549). A ~5%
    flip rate then puts p95 over the line on a seat whose fills are perfect. Worked example,
    seat 588 (ES trend_mtf, tick 0.25, sl 31, tp 32): BT 7419.0961 -> 7427.0961 = +8.00pts =
    +32t = exactly tp_ticks; live 7419.5 -> 7411.75 = -7.75pts = -31t = exactly -sl_ticks; the
    entry delta is 0.0 (the fill is PERFECT) and the 63-tick "slippage" is just 32 + 31.

    That is a STRATEGY-OUTCOME property — precisely what #1174 §3a removed the P&L gates in order
    to stop measuring. It re-entered through the tail guard.

    Deliberately BASIS-FREE and PRICE-BAND-FREE. Each side's move is computed inside its OWN
    frame (exit - entry), so a per-session basis offset — or a whole contract-month frame offset
    (#1249/M2, e.g. seat 253 where both sides hit TP at +100t on frames $12.73 apart) — cancels
    exactly and cannot manufacture or mask a flip. Tier is never consulted: T1 is defined partly
    by the price band, so filtering on it would make the gate score only pairs that already
    passed it (#1248's circular-filter gotcha).

    #1523 — `flip` is only the both-legs-resolved CORNER of the class this function describes.
    The docstring above defines case 2 as "live and backtest resolving opposite legs of the same
    bracket", but the predicate requires BOTH sides in {TP, SL}. A pair where live resolved its
    stop and the backtest resolved neither bracket leg is the same kind of event — the two sides
    exited on different triggers — and it is by far the larger population. Measured over the whole
    production bench (1,094 scored pairs, 2026-08-09):

        bt_leg/live_leg    n     median exit delta (ticks)   sign
        TP/TP            427                  -0.00          10% negative
        SL/SL            109                  -1.00          85% negative
        OTHER/OTHER      132                  +0.19          49% negative
        OTHER/SL         293                  -5.95         100% negative
        OTHER/TP          29                -424.28         100% negative
        TP/SL             25                +153.00           0% negative  <- flip
        SL/TP              5                -125.90         100% negative  <- flip

    The asymmetry that matters is WHICH SIDE pinned the leg. With the anchored exit model the
    exit delta reduces to `bt_move - live_move`, so:

    * **live pinned a leg** (`OTHER/SL`, `OTHER/TP`, and both flip shapes) — `live_move` is a
      CONSTANT (`-sl_ticks` / `+tp_ticks`), so the delta's sign is decided entirely by which side
      of that constant the BACKTEST's own move landed. It carries no information about the live
      fill. Production is 293/293 and 29/29 with `bt_move < live_move`, and the per-seat spreads
      say why: live stop exits cluster on the exact stop distance (seat 787: -15.00..-14.30) while
      the backtest's exit on the SAME trades always overshoots it (-19.70..-15.50). That is the
      backtest's stop-fill model being pessimistic, not the live fill diverging from its own
      bracket — and the ±2-tick leg tolerance is the only thing sorting one continuous phenomenon
      into `SL/SL` (small overshoot, scored near 0) and `OTHER/SL` (larger overshoot, scored as
      "favourable drift").
    * **the backtest pinned a leg and live did not** (`TP/OTHER`, `SL/OTHER`) — now `bt_move` is
      the constant and the delta measures where the LIVE exit landed relative to the modeled
      bracket. That IS fill quality, and it is exactly how an adverse stop fill more than a tick
      or two beyond the stop presents. These stay scored, and their measured distributions agree:
      median -3.00t / +0.31t, 52% / 47% negative — symmetric, unlike the 100%-negative rows above.

    So `divergent` is deliberately NOT "the legs differ"; it is "the LIVE side pinned a bracket leg
    and the backtest resolved a different one". `flip` is the corner of that where the backtest
    pinned the opposite leg, and keeps its exact prior meaning so the flip rate/skew metrics and
    the #1248 exclusion lever are unchanged.

    This is why every one of the fleet's median-gate breaches is FAVOURABLE (#1523: 20 of 20) —
    the same-leg populations, which do measure fill price against the same event, sit at a median
    of 0.00 ticks.

    Returns a dict:
      classifiable — both bracket offsets and all four prices were usable
      flip         — classifiable AND the two sides resolved different legs, both in {TP, SL}
      divergent    — classifiable AND live_leg in {TP, SL} AND bt_leg != live_leg. A superset of
                     `flip`. False when the live side did not pin a leg, because then the delta
                     still measures the live exit against a fixed reference.
      bt_leg / live_leg — "TP" | "SL" | "OTHER" | None
      direction    — "bt_tp_live_sl" | "bt_sl_live_tp" | None (only set on a flip)
    """
    miss = {"classifiable": False, "flip": False, "divergent": False, "bt_leg": None,
            "live_leg": None, "direction": None}
    if sl_ticks is None or tp_ticks is None:
        return miss
    if not (_is_finite_number(tick_size) and float(tick_size) > 0.0):
        return miss
    for price in (bt_entry, bt_exit, live_entry, live_exit):
        if not _is_finite_number(price):
            return miss
    ts = float(tick_size)
    d = float(bt_dir)
    bt_move = (float(bt_exit) - float(bt_entry)) * d / ts
    live_move = (float(live_exit) - float(live_entry)) * d / ts
    bt_leg = _bracket_leg(bt_move, sl_ticks, tp_ticks, tol_ticks)
    live_leg = _bracket_leg(live_move, sl_ticks, tp_ticks, tol_ticks)
    flip = (bt_leg != live_leg) and bt_leg in ("TP", "SL") and live_leg in ("TP", "SL")
    # #1523: the LIVE side pinned a bracket leg and the backtest resolved a different one, so
    # live_move is a constant and the delta only reports where the BACKTEST landed. `TP/OTHER`
    # and `SL/OTHER` are deliberately NOT divergent — there the backtest is the constant and the
    # delta is a genuine measurement of the live exit (an adverse stop fill lands exactly here).
    divergent = live_leg in ("TP", "SL") and bt_leg != live_leg
    direction = None
    if flip:
        direction = "bt_tp_live_sl" if bt_leg == "TP" else "bt_sl_live_tp"
    return {"classifiable": True, "flip": flip, "divergent": divergent, "bt_leg": bt_leg,
            "live_leg": live_leg, "direction": direction}


def accumulate_window(sessions, band_ticks, tick_size, timing_tol_secs, roll_intersected,
                      min_matched=DEFAULT_MIN_MATCHED, cross_seat=False,
                      expected_lag_secs=0.0,
                      # #1245: per-pair observability. `dump_pairs` prints one PAIR line per
                      # scored pair; `seat_id` only labels those lines.
                      dump_pairs=False, seat_id=None, evidence_based=True,
                      sl_ticks=None, tp_ticks=None,
                      bracket_flip_exclusion=False,
                      bracket_divergence_exclusion=False,
                      bracket_flip_tol_ticks=DEFAULT_BRACKET_FLIP_TOL_TICKS,
                      # #1525: derive the per-session fill-delta `basis` separately for the long
                      # and the short pairs of a direction-MIXED session. Off by default.
                      per_direction_basis=False,
                      per_direction_basis_min_pairs=DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS,
                      *, physical_lag_secs=None,
                      # #1323 step 2: judge tier TIMING against the measured physical envelope
                      # instead of the bar-wide pairing window. False is the one-flag rollback.
                      physical_timing_envelope=True) -> dict:
    """
    Accumulate per-session fidelity counts over the #589 rolling recent-N matched slice.

    The caller still loads a bounded staleness window. Inside that loaded evidence, the
    verdict unit is the most-recent `min_matched` matched pairs, while per-session basis is
    computed from ALL pairs in each contributing session because basis is a market-frame
    offset, not a fidelity score. Unmatched counts are restricted to sessions at/after the
    oldest selected matched timestamp so bug-era coverage gaps stop poisoning self-healed seats.

    #666 cross_seat: the recent-N slice is the #589 self-heal mechanism for a SINGLE seat —
    a seat's OWN old divergences age out as its own newer fills arrive. Under cross-seat
    pooling that assumption breaks: a CURRENT seat's own T0 (its own executor diverging) could
    be displaced out of the recent-N scored slice by newer SIBLING fills and ride through to
    execution_verified (Forge CRITICAL). Round-trips carry no source-seat identity here, so the
    safe fix is to SCORE THE FULL POOLED WINDOW in cross-seat mode (needed := all matched pairs):
    no displacement is possible and any divergence in the pooled evidence is fatal. Strictly
    conservative — it can only DEFER/quarantine more, never verify more; the 90-day staleness
    LOAD window still bounds how old a fatal pooled T0 can be. Single-seat keeps the recent-N
    self-heal verbatim.

    #1247 `evidence_based` chooses one evidence-backed model per leg per seat. False is a
    rollback-only compatibility lever that restores the pre-#1247 per-pair min-abs mixture.
    """
    t0 = 0
    t1 = 0
    t2 = 0
    matched = 0
    # issue #507: unmatched trades are a COVERAGE GAP, not an execution divergence, and must
    # NOT feed t0 (which unconditionally quarantines via decide_execution_verdict). unmatched_bt
    # = a backtest signal the live seat never executed (bench seats take only a fraction of
    # signals); unmatched_live = a live trade with no mutual-nearest backtest counterpart
    # (extra/phantom OR a timing-tolerance pairing artifact). t0 now counts ONLY per-trade fatal
    # divergences on actually-PAIRED trades (wrong action/size) — "a T0 never rides through".
    unmatched_bt_total = 0
    unmatched_live_total = 0
    # #690: paired-but-uncomputable round-trips — a live trade that DID time-pair a backtest signal
    # (so it is NOT overtrading / not unmatched_live) but is single-leg, so its entry XOR exit price
    # is None and it cannot be tier-classified. Excluded from the scored `matched` sample (not
    # error-deferred); surfaced as a count so decide_execution_verdict can DEFER a seat whose PAIRED
    # trades are mostly unverifiable (the verdict on the scorable minority would be a biased sample).
    matched_unscorable = 0
    regimes_seen = set()
    # #1517: the subset of regimes_seen that was actually MEASURED from loadable bars, as
    # opposed to classify_session_regime's `low_vol` degradation fallback. Only this set is
    # persisted as the seat's label identities and unioned at the archetype layer.
    regimes_measured = set()
    sessions_seen = set()
    # #736: realized P&L over the scored matched set, accumulated per-contract (price-delta x
    # direction, size-normalized). Deps #472/#473 are CLOSED, so the prior "pnl_gap intentionally
    # NULL" deferral is satisfied — we now compute the REAL gap from each side's frame-internal
    # realized P&L (exit - entry), not a fabricated one-sided number. live/bt are summed over the
    # SAME scored pairs that increment `matched`; every such pair has finite entry/exit on both
    # sides (classify_trade_tier DEFERs the whole seat otherwise), so the sums are always well-
    # defined. pnl_gap (live - bt) is the persisted diagnostic; live_pnl/bt_pnl drive the gate.
    live_pnl_net = 0.0
    bt_pnl_net = 0.0
    pnl_scored = 0
    # #835: P&L-orthogonal fill-fidelity samples — per-leg (entry, exit) SIGNED adverse fill delta
    # in ticks, basis-corrected, over the SAME scored pairs that increment `matched`. Adverse-
    # oriented (positive = the live fill was WORSE than the modeled fill for the trade's direction),
    # so the median reflects a consistently adverse CENTER while symmetric copy-lag noise cancels
    # (the #718 false-fail class the old magnitude/rate gate tripped on). Medianed per leg in
    # _result; both None when no scored pairs (mirrors live_pnl/bt_pnl -> gate skipped).
    entry_fill_deltas = []
    exit_fill_deltas = []
    # The raw/gated pair is a stable output contract shared with the exit leg. On ENTRY the
    # lists are equal by construction after #1359; exit keeps raw versus anchored diagnostics.
    entry_fill_deltas_raw = []
    exit_fill_deltas_raw = []
    entry_lateness_secs = []
    late_entry_pairs = 0
    exit_fill_deltas_adj = []
    n_exit_adj_selected = 0
    # #1248 (M1): bracket-outcome flip accounting. Every pair that reaches the fill-delta block is
    # a flip CANDIDATE — that count is the stable denominator for the flip rate, so the rate reads
    # the same whether or not the exclusion flag actually removed the flips from the accumulators.
    # (len(entry_fill_deltas_raw) shrinks under exclusion; this does not.)
    n_bracket_candidate_pairs = 0
    bracket_flip_count = 0
    bracket_flip_bt_tp_live_sl = 0
    bracket_flip_bt_sl_live_tp = 0
    # Pairs the classifier could not judge — no sl_ticks/tp_ticks on the winner, or an unusable
    # price/tick_size. Counted and REPORTED rather than silently treated as "not a flip and
    # therefore fine" (#1248 AC 8): a fleet-wide jump here means the geometry source regressed,
    # which would make the whole exclusion a silent no-op (the #533 dead-gate class).
    bracket_flip_unclassifiable_pairs = 0
    # #1523: the wider bracket-OUTCOME divergence population — flips PLUS the pairs where only one
    # side pinned a bracket leg. Counted unconditionally on both exclusion paths (same discipline
    # as the flip counters) so one nightly run measures the class whether or not it is excluded.
    bracket_divergent_count = 0
    bracket_divergent_live_leg_only = 0
    _bracket_exclusion_active = bool(bracket_flip_exclusion)
    _divergence_exclusion_active = bool(bracket_divergence_exclusion)
    # #1525: per-direction basis accounting. Measured on BOTH paths (the split is always
    # computed; only whether it is USED is flag-gated), same discipline as the #1248/#1523
    # flip counters — one nightly cycle then compares the two paths off these keys alone.
    _per_direction_basis_active = bool(per_direction_basis)
    try:
        _per_direction_min_pairs = int(per_direction_basis_min_pairs)
    except Exception:
        _per_direction_min_pairs = DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS
    # A floor below 2 would re-open the singleton self-fitting hole the constant documents, so
    # it is clamped here rather than trusted from the caller.
    _per_direction_min_pairs = max(2, _per_direction_min_pairs)
    per_direction_basis_mixed_sessions = 0
    per_direction_basis_groups_used = 0
    per_direction_basis_fallback_groups = 0
    per_direction_basis_max_split_ticks = None
    # #1247: initialized before _result() closes over the exit evidence provenance below.
    n_exit_bracket = 0
    n_exit_flatten = 0
    n_exit_unresolved = 0
    seat_exit_model = "absolute"
    # #1339: entry lateness remains diagnostic only; its threshold is the measured envelope.
    late_entry_threshold_secs = (
        MEASURED_PHYSICAL_ENTRY_LAG_SECS
        if physical_lag_secs is None else float(physical_lag_secs)
    )
    # #1323 step 2: the tier TIMING interval. `expected_lag_secs` stays the pairing window;
    # this is the separate, measured on-time envelope the T1/T2 judgment is scored against.
    # A missing physical input deliberately preserves the byte-identical bar-wide judgment.
    if physical_timing_envelope and physical_lag_secs is not None:
        tier_timing_lag_secs = float(physical_lag_secs)
    else:
        tier_timing_lag_secs = float(expected_lag_secs)
    # Pairs the narrower envelope moved off `timing_ok` — i.e. entries the bar-wide window
    # scored as on-time and the measured one does not. Counted so the blast radius of this
    # change is auditable per seat without re-running the scorer under both models.
    timing_demoted_pairs = 0

    def _result(error_defer):
        # coverage = fraction of pairable backtest signals the live seat actually executed AND
        # SCORED. unmatched_live is NOT in the denominator (not part of the backtest signal set).
        # #690: a paired-but-uncomputable round-trip's BT partner is mapped (so NOT in unmatched_bt)
        # but its live side is counted as matched_unscorable, not `matched` — so that BT signal sits
        # in NEITHER coverage term. Coverage is therefore "fraction executed and scorable", and the
        # unscorable share is gated separately (matched_unscorable / paired) rather than via coverage.
        denom = matched + unmatched_bt_total
        coverage = (matched / denom) if denom > 0 else 0.0
        # #736: only surface realized P&L when at least one pair was scored. With no scored
        # pairs the seat defers on the min_matched floor anyway; None keeps pnl_gap absent
        # (NOT a fabricated 0.0) and signals decide_execution_verdict to skip the pnl gate.
        live_pnl = live_pnl_net if pnl_scored > 0 else None
        bt_pnl = bt_pnl_net if pnl_scored > 0 else None
        pnl_gap = (live_pnl_net - bt_pnl_net) if pnl_scored > 0 else None
        # #835: median SIGNED adverse fill delta (ticks) per leg over the scored set. None (not a
        # fabricated 0.0) when a leg has no scored samples, so decide_execution_verdict skips the
        # gate exactly as it skips the P&L gate — never a false pass on absent evidence.
        median_entry_fill_delta_ticks = _median(entry_fill_deltas) if entry_fill_deltas else None
        median_exit_fill_delta_ticks = _median(exit_fill_deltas) if exit_fill_deltas else None
        # #1166: raw medians (pre lag/anchor adjustment) — display/audit only, never gated on.
        median_entry_fill_delta_ticks_raw = _median(entry_fill_deltas_raw) if entry_fill_deltas_raw else None
        median_exit_fill_delta_ticks_raw = _median(exit_fill_deltas_raw) if exit_fill_deltas_raw else None
        # #1174 (§3c): p95 of |per-leg fill delta| over the SAME adjusted scored set the median
        # gate consumes. None (not 0.0) when a leg has no scored samples so decide_execution_verdict
        # skips the tail guard exactly as it skips the median gate — never a false pass on absent
        # evidence. Fed alongside the medians into the verdict fn.
        entry_fill_delta_p95_ticks = (
            _percentile([abs(x) for x in entry_fill_deltas], 95) if entry_fill_deltas else None)
        exit_fill_delta_p95_ticks = (
            _percentile([abs(x) for x in exit_fill_deltas], 95) if exit_fill_deltas else None)
        # #1523 (decision 2): the same tail, measured as DISPERSION AROUND THE SEAT'S OWN MEDIAN
        # instead of around zero — p95(|delta - median|). This is the measure that is genuinely
        # independent of the centre the median gate already owns. Recorded UNCONDITIONALLY on both
        # paths (only the GATING is flag-gated), so the "is the tail confounded by the centre?"
        # question is answerable from any nightly log rather than from a one-off dry-run. None
        # exactly where the zero-anchored sibling is None — never a fabricated 0.0 on absent
        # evidence. By construction it differs from the zero-anchored p95 by at most |median|,
        # which the median gate has already bounded to max_fill_delta_ticks by the time the tail
        # guard is reachable (see DEFAULT_FILL_DELTA_TAIL_CENTERED).
        entry_fill_delta_p95_centered_ticks = (
            _percentile([abs(x - median_entry_fill_delta_ticks) for x in entry_fill_deltas], 95)
            if entry_fill_deltas else None)
        exit_fill_delta_p95_centered_ticks = (
            _percentile([abs(x - median_exit_fill_delta_ticks) for x in exit_fill_deltas], 95)
            if exit_fill_deltas else None)
        # Entry's gated and raw series are equal by construction. The exit retains its
        # pure-anchored sibling because bracket exits have a second physical reference.
        median_exit_fill_delta_ticks_adj = _median(exit_fill_deltas_adj) if exit_fill_deltas_adj else None
        entry_fill_delta_p95_ticks_raw = (
            _percentile([abs(x) for x in entry_fill_deltas_raw], 95) if entry_fill_deltas_raw else None)
        exit_fill_delta_p95_ticks_raw = (
            _percentile([abs(x) for x in exit_fill_deltas_raw], 95) if exit_fill_deltas_raw else None)
        exit_fill_delta_p95_ticks_adj = (
            _percentile([abs(x) for x in exit_fill_deltas_adj], 95) if exit_fill_deltas_adj else None)
        # #1248 (M1): flip rate over the STABLE candidate denominator (see the counter comment),
        # and the direction skew that separates ordinary strategy variance from a real execution
        # defect. skew = majority_direction / total_flips, so 0.5 is perfectly symmetric and 1.0 is
        # entirely one-sided. None below one flip — a ratio over an empty set is not a diagnostic.
        bracket_flip_rate = (
            (bracket_flip_count / n_bracket_candidate_pairs)
            if n_bracket_candidate_pairs > 0 else None)
        bracket_flip_direction_skew = (
            (max(bracket_flip_bt_tp_live_sl, bracket_flip_bt_sl_live_tp) / bracket_flip_count)
            if bracket_flip_count > 0 else None)
        # #1523: same stable denominator as the flip rate, so flip rate and divergence rate are
        # directly comparable on one line and neither moves when an exclusion path removes pairs.
        bracket_divergent_rate = (
            (bracket_divergent_count / n_bracket_candidate_pairs)
            if n_bracket_candidate_pairs > 0 else None)
        return {
            "t0": t0, "t1": t1, "t2": t2, "matched": matched,
            "unmatched_bt": unmatched_bt_total, "unmatched_live": unmatched_live_total,
            "matched_unscorable": matched_unscorable,
            "coverage": coverage,
            "regimes": len(regimes_seen), "sessions": len(sessions_seen),
            # #1517: persist the label IDENTITIES alongside the cardinality. `regimes` alone
            # cannot be unioned across seats — archetype_verify could only max() it, which made
            # the pooled `regimes >= 2` gate mathematically identical to the seat-level gate
            # #1174 demoted. The label set is what makes a true cross-seat union possible.
            # MEASURED labels only: a degradation-derived `low_vol` must never become another
            # seat's second regime. len(labels) <= regimes by construction, so the max() floor
            # in pool_archetype_evidence keeps the correction monotone.
            "regime_labels": encode_regime_labels(regimes_measured),
            "roll_intersected": bool(roll_intersected),
            "pnl_gap": pnl_gap, "live_pnl": live_pnl, "bt_pnl": bt_pnl,
            "median_entry_fill_delta_ticks": median_entry_fill_delta_ticks,
            "median_exit_fill_delta_ticks": median_exit_fill_delta_ticks,
            "median_entry_fill_delta_ticks_raw": median_entry_fill_delta_ticks_raw,
            "median_exit_fill_delta_ticks_raw": median_exit_fill_delta_ticks_raw,
            "entry_fill_delta_p95_ticks": entry_fill_delta_p95_ticks,
            "exit_fill_delta_p95_ticks": exit_fill_delta_p95_ticks,
            # #1523 (decision 2): centre-relative tail, recorded on both paths.
            "entry_fill_delta_p95_centered_ticks": entry_fill_delta_p95_centered_ticks,
            "exit_fill_delta_p95_centered_ticks": exit_fill_delta_p95_centered_ticks,
            "median_exit_fill_delta_ticks_adj": median_exit_fill_delta_ticks_adj,
            "entry_fill_delta_p95_ticks_raw": entry_fill_delta_p95_ticks_raw,
            "exit_fill_delta_p95_ticks_raw": exit_fill_delta_p95_ticks_raw,
            "exit_fill_delta_p95_ticks_adj": exit_fill_delta_p95_ticks_adj,
            "n_exit_adj_selected": n_exit_adj_selected,
            "n_scored_pairs": len(entry_fill_deltas_raw),
            # #1339: late-entry diagnostics are independent of the selected credit model.
            "late_entry_pairs": late_entry_pairs,
            "late_entry_rate": (
                late_entry_pairs / len(entry_fill_deltas_raw)
                if entry_fill_deltas_raw else None),
            "median_entry_lateness_secs": (
                _median(entry_lateness_secs) if entry_lateness_secs else None),
            "p95_entry_lateness_secs": (
                _percentile(entry_lateness_secs, 95) if entry_lateness_secs else None),
            "physical_lag_secs": late_entry_threshold_secs,
            # #1323 step 2: the interval the T1/T2 timing judgment was scored against, and how
            # many scored pairs the bar-wide window would have passed but this one does not.
            "tier_timing_lag_secs": tier_timing_lag_secs,
            "physical_timing_envelope": bool(physical_timing_envelope),
            "timing_demoted_pairs": timing_demoted_pairs,
            # #1247: the physical exit evidence split is recorded for auditability.
            "exit_model_selected": seat_exit_model,
            "n_exit_bracket": n_exit_bracket,
            "n_exit_flatten": n_exit_flatten,
            "n_exit_unresolved": n_exit_unresolved,
            # #1248 (M1): bracket-outcome flip diagnostics. Recorded on BOTH paths — the
            # classifier always runs, only the EXCLUSION is flag-gated — so one nightly cycle
            # comparing the two paths reads straight off these keys.
            "bracket_flip_count": bracket_flip_count,
            "bracket_flip_rate": bracket_flip_rate,
            "bracket_flip_bt_tp_live_sl": bracket_flip_bt_tp_live_sl,
            "bracket_flip_bt_sl_live_tp": bracket_flip_bt_sl_live_tp,
            "bracket_flip_direction_skew": bracket_flip_direction_skew,
            "bracket_flip_unclassifiable_pairs": bracket_flip_unclassifiable_pairs,
            "bracket_flip_candidate_pairs": n_bracket_candidate_pairs,
            "bracket_flip_excluded": _bracket_exclusion_active,
            # #1523: the wider divergence class (flips ⊆ divergent). Same both-paths discipline.
            "bracket_divergent_count": bracket_divergent_count,
            "bracket_divergent_rate": bracket_divergent_rate,
            "bracket_divergent_live_leg_only": bracket_divergent_live_leg_only,
            "bracket_divergence_excluded": _divergence_exclusion_active,
            # #1525: per-direction basis diagnostics. `mixed_sessions` and `max_split_ticks`
            # are measured on both paths; `groups_used`/`fallback_groups` only move when the
            # flag is active (with it off every group is, by definition, a fallback-to-deployed).
            "per_direction_basis_active": _per_direction_basis_active,
            "per_direction_basis_mixed_sessions": per_direction_basis_mixed_sessions,
            "per_direction_basis_groups_used": per_direction_basis_groups_used,
            "per_direction_basis_fallback_groups": per_direction_basis_fallback_groups,
            "per_direction_basis_max_split_ticks": per_direction_basis_max_split_ticks,
            "error_defer": error_defer,
        }

    # #690: build the recent-N window over ALL pairs — computable AND paired-uncomputable — so the
    # unscorable count and the scored `matched` count share ONE window. (Forge HIGH: counting
    # matched_unscorable over the FULL load while `matched` is the recent-N slice would let stale
    # clean history dilute a CURRENT linkage gap; the rate gate's denominator must be the seat's
    # PAIRED trades in the SCORED window, matching the comment in decide_execution_verdict.) A
    # paired round-trip whose LIVE side is uncomputable (single-leg) cannot be tier-classified, so
    # WITHIN the selected window it is counted as matched_unscorable (excluded from scoring; never
    # error-defers the seat); its backtest partner already mapped (it is NOT unmatched_bt). An
    # UNPAIRED uncomputable round-trip never enters `pairs` (it is unmatched_live — overtrading).
    all_pairs = []
    original_index = 0
    for session_index, session in enumerate(sessions):
        for pair in session.get("pairs") or []:
            _, _live = _pair_parts(pair)
            all_pairs.append({
                "session_index": session_index,
                "pair": pair,
                "sort_epoch": _pair_sort_epoch(pair),
                "original_index": original_index,
                "unscorable": bool(isinstance(_live, dict) and _live.get("uncomputable")),
            })
            original_index += 1

    try:
        needed = int(min_matched)
    except Exception:
        needed = DEFAULT_MIN_MATCHED
    if needed < 1:
        needed = DEFAULT_MIN_MATCHED

    # #666: in cross-seat mode score EVERY pooled pair (no recent-N truncation) so a current-seat
    # T0 can never be displaced by newer sibling fills. max() keeps the fewer-than-N benign-defer
    # path intact. (#690: the pool now includes paired-uncomputable pairs; counting them over the
    # same full pooled window keeps the rate-gate numerator/denominator windows aligned — the
    # residual cross-seat sibling dilution is inherent to #666's full-pool design and default-OFF.)
    if cross_seat:
        needed = max(needed, len(all_pairs))

    # Stable, deterministic #589 slice over the combined pool: equal timestamps fall back to
    # original traversal order. Fewer than N pairs -> keep all (the count gate emits the benign
    # defer rather than silently dropping evidence).
    ordered_pairs = sorted(all_pairs, key=lambda item: (item["sort_epoch"], item["original_index"]))
    selected_pairs = ordered_pairs[-needed:] if len(ordered_pairs) >= needed else ordered_pairs
    # Within the SAME selected window: computable pairs are scored (matched, below); paired-
    # uncomputable pairs are counted (matched_unscorable) for the rate gate — one shared window.
    selected_by_session = {}
    for item in selected_pairs:
        if item["unscorable"]:
            matched_unscorable += 1
            continue
        selected_by_session.setdefault(item["session_index"], []).append(item)

    # #1247: per-seat exit-model evidence split. One model per leg per seat, chosen by the
    # DOMINANT physical evidence across that seat's scored pairs — never per-pair by
    # magnitude (which is not order-safe: the median of per-pair minima is bounded by
    # neither single-model median). "unresolved" is grouped with "absolute" because the
    # fail-closed fallback is the reference that grants no slack.
    for _items in selected_by_session.values():
        for _item in _items:
            # A `pair` is dict-shaped on the production path but 2-TUPLE-shaped for the legacy
            # positional callers the engine test-suite exercises — go through _pair_parts (the
            # same accessor the scoring loop uses) instead of assuming the dict shape, and treat
            # anything that does not yield a live_trade dict carrying an explicit label as
            # UNRESOLVED (fail-closed: no bracket slack from an unlabelled pair).
            _lt = None
            try:
                _, _lt = _pair_parts(_item.get("pair"))
            except Exception:
                _lt = None
            _m = _lt.get("exit_model") if isinstance(_lt, dict) else None
            if _m == "bracket":
                n_exit_bracket += 1
            elif _m == "absolute":
                n_exit_flatten += 1
            else:
                n_exit_unresolved += 1
    # Strict majority required for the anchored (slack-granting) model. A tie falls to
    # absolute — fail-closed.
    seat_exit_model = ("bracket"
                       if n_exit_bracket > (n_exit_flatten + n_exit_unresolved)
                       else "absolute")
    if not evidence_based:
        seat_exit_model = "mixture"

    # Span start = earliest session_date among sessions holding a SELECTED pair, computed in the
    # SAME basis as the `session_date >= span_start_date` comparison below. (#589 review: the
    # first cut derived span_start from a UTC epoch->date while session_date is the tz-naive
    # session column — the two agree on a UTC host like dora but diverge <=1 day on a non-UTC
    # host, which could exclude a boundary session's unmatched counts and inflate coverage.
    # Keying off the selected sessions' own dates removes the cross-tz coupling entirely.)
    selected_session_dates = [
        _session_date_value(sessions[idx].get("session_date"))
        for idx in selected_by_session
    ]
    selected_session_dates = [d for d in selected_session_dates if d is not None]
    span_start_date = min(selected_session_dates) if selected_session_dates else None

    for session_index, session in enumerate(sessions):
        pairs = session.get("pairs") or []
        diffs = []
        # #1525: the same entry diffs, additionally bucketed by the BACKTEST direction of the
        # pair. Long and short entry slippage enters `diffs` with opposite PRICE signs (a long
        # pays up, a short receives down), so in a direction-mixed session the session-wide
        # median is pulled by the direction mixture rather than by the market-frame offset the
        # basis exists to recover. Bucketed unconditionally so the diagnostics below measure the
        # split whether or not it is used. Keyed off the SAME predicate the scoring loop's
        # `_bt_dir` uses, so a pair can never be grouped under one direction and scored as the
        # other.
        diffs_by_dir = {"L": [], "S": []}
        for pair in pairs:
            bt_trade, live_trade = _pair_parts(pair)
            try:
                _diff = float(live_trade.get("entry_price")) - float(bt_trade.get("entry_price"))
            except Exception:
                continue
            diffs.append(_diff)
            _dir_key = _bt_direction_key(bt_trade)
            if _dir_key is not None:
                diffs_by_dir[_dir_key].append(_diff)
        # The deployed session-wide value. Held under its own name because `basis` is rebound
        # per pair below — reusing one name would make the fallback read the PREVIOUS pair's
        # basis instead of the session's.
        session_basis = _median(diffs) if diffs else 0.0

        # Per-direction basis applies to direction-MIXED sessions only. In a single-direction
        # session that direction's diffs ARE the session's diffs, so its median is the
        # session-wide median by construction — restricting to mixed sessions keeps the
        # single-direction path byte-identical rather than merely numerically equal, and keeps
        # the counters below meaningful.
        _session_is_mixed = bool(diffs_by_dir["L"] and diffs_by_dir["S"])
        _basis_by_dir = {}
        # Provenance, tracked explicitly rather than inferred from `basis != session_basis`: a
        # direction whose own median happens to EQUAL the session-wide one still used the
        # directional branch, and a value comparison would report it as `session` and hide that.
        _dir_basis_used = set()
        if _session_is_mixed:
            per_direction_basis_mixed_sessions += 1
            _split = abs(_median(diffs_by_dir["L"]) - _median(diffs_by_dir["S"]))
            if _is_finite_number(tick_size) and float(tick_size) > 0.0:
                _split_ticks = _split / float(tick_size)
                if (per_direction_basis_max_split_ticks is None
                        or _split_ticks > per_direction_basis_max_split_ticks):
                    per_direction_basis_max_split_ticks = _split_ticks
            for _d, _dd in diffs_by_dir.items():
                if _per_direction_basis_active and len(_dd) >= _per_direction_min_pairs:
                    _basis_by_dir[_d] = _median(_dd)
                    _dir_basis_used.add(_d)
                    per_direction_basis_groups_used += 1
                else:
                    # Fail-closed: below the floor (or with the flag off) the group keeps the
                    # deployed session-wide basis. A too-small group must never get its own
                    # centre — see DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS.
                    _basis_by_dir[_d] = session_basis
                    per_direction_basis_fallback_groups += 1

        for item in selected_by_session.get(session_index, []):
            pair = item["pair"]
            bt_trade, live_trade = _pair_parts(pair)
            # The basis this pair is actually scored against. Equal to `session_basis` on every
            # path except an active-flag, mixed-session, above-floor direction group — and on
            # an unreadable direction, which falls back rather than raising (the pair is about
            # to DEFER inside classify_trade_tier anyway).
            _pair_dir_key = _bt_direction_key(bt_trade)
            basis = _basis_by_dir.get(_pair_dir_key, session_basis)
            tier = classify_trade_tier(bt_trade, live_trade, band_ticks, tick_size, basis, timing_tol_secs,
                                       expected_lag_secs=expected_lag_secs,
                                       timing_lag_secs=tier_timing_lag_secs)
            if tier == "DEFER":
                return _result(error_defer=True)
            # #1323 step 2: count the pairs the measured envelope moved off `timing_ok`. Read
            # from the same timestamps the classifier used; a non-finite pair already DEFERred
            # above, so this never silently skips a scored pair.
            _tt_bt = bt_trade.get("entry_time_s")
            _tt_lv = live_trade.get("opened_at_s")
            if (tier_timing_lag_secs != float(expected_lag_secs)
                    and _is_finite_number(_tt_bt) and _is_finite_number(_tt_lv)):
                _tt_delta = float(_tt_lv) - float(_tt_bt)
                if (_lag_interval_distance(_tt_delta, float(expected_lag_secs)) <= float(timing_tol_secs)
                        and _lag_interval_distance(_tt_delta, tier_timing_lag_secs) > float(timing_tol_secs)):
                    timing_demoted_pairs += 1
            matched += 1
            # #736: per-contract realized P&L (size-normalized) over the scored set.
            # classify_trade_tier already proved all four prices finite for a non-DEFER pair, so
            # this never silently drops a scored pair — the finite guard is belt-and-suspenders.
            # Each side uses its OWN action sign (Buy=+1 long / Sell=-1 short); a non-T0 pair
            # shares one action and a T0 quarantines the seat before the gate runs. Realized P&L
            # is frame-internal (exit-entry within each side's own frame), so the #472/#473
            # entry-marking / basis offsets — which bias slippage magnitude — cancel here.
            _be, _bx = bt_trade.get("entry_price"), bt_trade.get("exit_price")
            _le, _lx = live_trade.get("entry_price"), live_trade.get("exit_price")
            if (_is_finite_number(_be) and _is_finite_number(_bx)
                    and _is_finite_number(_le) and _is_finite_number(_lx)):
                # Long=+1 / Short=-1. Both sides are "Buy"/"Sell" on this schema (live derived
                # from position qty ~L930; BT from Direction Long->Buy ~L1375); accept the raw
                # "Long"/"Short" vocabulary too so a future schema feeding it can't silently
                # invert a short's sign (defensive — never reached on current data).
                _bt_dir = 1.0 if bt_trade.get("action") in ("Buy", "Long") else -1.0
                _live_dir = 1.0 if live_trade.get("action") in ("Buy", "Long") else -1.0
                # Per-contract: size is NOT multiplied in. For a scored (non-T0) pair the size
                # check in classify_trade_tier has already forced live size == size_baseline, so
                # size is one constant across the set and the per-instrument point-value multiplier
                # cancels in the fraction test and is sign-invariant for the live>0 floor. Keep this
                # size-free — multiplying size in would re-couple the fraction to size drift.
                bt_pnl_net += (float(_bx) - float(_be)) * _bt_dir
                live_pnl_net += (float(_lx) - float(_le)) * _live_dir
                pnl_scored += 1
                # #835: per-leg SIGNED adverse fill delta in ticks, basis-corrected (same frame
                # correction classify_trade_tier's band uses). Adverse orientation: for the trade's
                # direction a WORSE-than-modeled fill is positive. Entry — paying more (long) /
                # receiving less (short) is adverse: _bt_dir * ((live_entry - basis) - bt_entry).
                # Exit — selling for less (long) / buying back for more (short) is adverse:
                # -_bt_dir * ((live_exit - basis) - bt_exit). Divided by tick_size -> ticks.
                if _is_finite_number(tick_size) and float(tick_size) > 0.0:
                    _ts = float(tick_size)
                    _raw_entry = _bt_dir * ((float(_le) - float(basis)) - float(_be)) / _ts
                    _raw_exit = -_bt_dir * ((float(_lx) - float(basis)) - float(_bx)) / _ts
                    # #1248 (M1): classify the pair's bracket outcome BEFORE it enters any
                    # fill-delta accumulator. Runs unconditionally (the diagnostic is always
                    # recorded); only the EXCLUSION below is flag-gated, so a single nightly
                    # cycle can compare both paths off the same counters. Uses the RAW prices,
                    # not the basis-corrected deltas — each side's move is frame-internal, so
                    # basis and contract-frame offsets cancel by construction.
                    _flip = classify_bracket_flip(
                        _be, _bx, _le, _lx, _bt_dir, tick_size,
                        sl_ticks, tp_ticks, tol_ticks=bracket_flip_tol_ticks)
                    n_bracket_candidate_pairs += 1
                    if not _flip["classifiable"]:
                        bracket_flip_unclassifiable_pairs += 1
                    elif _flip["flip"]:
                        bracket_flip_count += 1
                        if _flip["direction"] == "bt_tp_live_sl":
                            bracket_flip_bt_tp_live_sl += 1
                        else:
                            bracket_flip_bt_sl_live_tp += 1
                    # #1523: the wider class, counted independently of the flip branch above so a
                    # flip increments BOTH (flips ⊆ divergent) and the two rates stay comparable.
                    # `live_leg_only` is the non-flip remainder — the backtest resolved no bracket
                    # leg at all — which is the one-directional-by-construction population.
                    if _flip["classifiable"] and _flip["divergent"]:
                        bracket_divergent_count += 1
                        if not _flip["flip"]:
                            bracket_divergent_live_leg_only += 1
                    # A flip is a bracket-OUTCOME divergence, not a fill-price divergence: the
                    # exit "slippage" it manufactures is mechanically tp_ticks + sl_ticks
                    # regardless of how good the fills were. Drop it from the fill-delta
                    # accumulators (all six lists, so the raw/adjusted audit trail stays
                    # consistent with the mixture the gate reads) and keep it as its own metric.
                    # It stays in `matched`, in the tier counts and in the realized-P&L sums —
                    # it IS a real matched trade; it just is not evidence about fill quality.
                    # #1523 extends the SAME removal to the wider divergence class behind its own
                    # independent flag, so the #1248 lever's meaning is unchanged and the two can
                    # be measured separately. Neither is on by default.
                    _flip_pair_excluded = bool(
                        (_flip["flip"] and _bracket_exclusion_active)
                        or (_flip["divergent"] and _divergence_exclusion_active))
                    if _flip_pair_excluded:
                        _skip_deltas = True
                    else:
                        _skip_deltas = False
                        entry_fill_deltas_raw.append(_raw_entry)
                        exit_fill_deltas_raw.append(_raw_exit)
                    # #1339: measure late entries under BOTH credit models. Keep this series
                    # aligned with the fill-delta accumulators: a bracket-flip-excluded pair is
                    # excluded from every per-pair diagnostic, never just some of them.
                    _bt_t = bt_trade.get("entry_time_s")
                    _lv_t = live_trade.get("opened_at_s")
                    _entry_lateness = None
                    _late_entry = False
                    if _is_finite_number(_bt_t) and _is_finite_number(_lv_t):
                        _entry_lateness = float(_lv_t) - float(_bt_t)
                        _late_entry = _entry_lateness > late_entry_threshold_secs
                        if not _skip_deltas:
                            entry_lateness_secs.append(_entry_lateness)
                            if _late_entry:
                                late_entry_pairs += 1
                    # #1359 split verdict: #1247's min(|raw|,|adj|) escape question is moot
                    # on ENTRY (the model was removed) and stands on EXIT (evidence-based
                    # selection is the live model). Bracket exits retain their independent,
                    # actual-fill anchor even though entries always score their raw delta.
                    _gated_entry = _raw_entry
                    _full_entry_drift = (float(_le) - float(basis)) - float(_be)
                    _anchored_exit_delta = -_bt_dir * (
                        (float(_lx) - float(basis)) - (float(_bx) + _full_entry_drift)) / _ts
                    _gated_exit = select_gated_exit_delta(
                        _raw_exit, _anchored_exit_delta,
                        evidence_based=evidence_based, exit_model=seat_exit_model)
                    _d_x_adj = _anchored_exit_delta
                    if not _skip_deltas:
                        entry_fill_deltas.append(_raw_entry)
                        exit_fill_deltas.append(_gated_exit)
                        exit_fill_deltas_adj.append(_anchored_exit_delta)
                        if _gated_exit != _raw_exit:
                            n_exit_adj_selected += 1
                    # Per-pair dump: entry is raw by construction; exit includes its anchored
                    # diagnostic and the gated values that the scorer actually consumed.
                    if dump_pairs:
                        # #1339: use the accounting locals for timing observability; do not
                        # recompute or read a prior accumulator element on an excluded pair.
                        _d_bt_t = _bt_t
                        _d_lv_t = _lv_t
                        _d_dt = _entry_lateness
                        print(
                            f"PAIR seat={seat_id} "
                            f"sess={_session_date_value(session.get('session_date'))} "
                            f"tier={tier} dir={'L' if _bt_dir > 0 else 'S'} "
                            f"basis={float(basis):.6g} "
                            f"bt_e={float(_be):.6g} lv_e={float(_le):.6g} "
                            f"bt_x={float(_bx):.6g} lv_x={float(_lx):.6g} "
                            f"d_e={_raw_entry:+.4f} d_x={_raw_exit:+.4f} "
                            f"d_x_adj={_d_x_adj:+.4f} "
                            # #1265 gate fields, read from the LOCALS the seam produced for THIS
                            # pair rather than from series[-1] — an excluded pair (#1248) never
                            # reaches the series, so series[-1] would report a different pair.
                            f"d_e_gate={_gated_entry:+.4f} "
                            f"d_x_gate={_gated_exit:+.4f} "
                            # #1248: the bracket-outcome label for this pair, so a labeling
                            # pass (#1246) reads it straight off the dump instead of
                            # re-deriving the geometry. `excluded` says whether the flip
                            # exclusion actually removed it from the accumulators.
                            f"bt_leg={_flip['bt_leg']} lv_leg={_flip['live_leg']} "
                            f"flip={'1' if _flip['flip'] else '0'} "
                            f"flip_excluded={'1' if _flip_pair_excluded else '0'} "
                            # #1523: appended after the established fields so the dump's field
                            # ORDER is unchanged for anything parsing it positionally.
                            f"divergent={'1' if _flip['divergent'] else '0'} "

                            f"bt_t={_d_bt_t} lv_t={_d_lv_t} "
                            f"dt_s={'None' if _d_dt is None else format(_d_dt, '.1f')} "
                            # #1339: appended so the established dump field order is unchanged.
                            f"late_entry={'1' if _late_entry else '0'} "
                            f"entry_lateness_s={'None' if _entry_lateness is None else format(_entry_lateness, '+.1f')} "
                            # #1525: which basis the `basis=` field above actually carries, so a
                            # dump can be re-scored without re-deriving the session grouping.
                            # Reads the PROVENANCE set, not `basis != session_basis` — the two
                            # disagree exactly when a direction's own median coincides with the
                            # session's, which is the case a value comparison would misreport.
                            # Appended last, so the established field ORDER is unchanged.
                            f"basis_src={'dir' if _pair_dir_key in _dir_basis_used else 'session'} "
                            f"session_basis={float(session_basis):.6g}"
                        )
            if tier == "T0":
                t0 += 1
            elif tier == "T1":
                t1 += 1
            elif tier == "T2":
                t2 += 1

        session_date = _session_date_value(session.get("session_date"))
        try:
            unmatched_bt = int(session.get("unmatched_bt") or 0)
            unmatched_live = int(session.get("unmatched_live") or 0)
        except Exception:
            return _result(error_defer=True)
        if span_start_date is None:
            unmatched_bt_total += unmatched_bt
            unmatched_live_total += unmatched_live
        elif session_date is None:
            if unmatched_bt or unmatched_live:
                return _result(error_defer=True)
        else:
            try:
                if session_date >= span_start_date:
                    unmatched_bt_total += unmatched_bt
                    unmatched_live_total += unmatched_live
            except Exception:
                if unmatched_bt or unmatched_live:
                    return _result(error_defer=True)

        if selected_by_session.get(session_index):
            session_bars = session.get("session_bars") or []
            session_regime = classify_session_regime(session_bars, session.get("regime_baseline"))
            regimes_seen.add(session_regime)
            # #1517: only a MEASURED classification may donate a member to the pooled union.
            # A degraded `low_vol` still counts toward regime_buckets_covered (unchanged
            # behaviour) but must not become another seat's second regime.
            if regime_classification_is_measured(session_bars):
                regimes_measured.add(session_regime)
            if session_date is not None:
                sessions_seen.add(session_date)

    return _result(error_defer=False)


def decide_execution_verdict(t0, t1, t2, matched, regimes, sessions, roll_intersected, pnl_gap,
                             min_matched, t1_rate_threshold, min_regimes, min_sessions,
                             coverage=1.0, coverage_min=0.0,
                             unmatched_live=0, unmatched_live_rate_max=1.0,
                             match_staleness_days=None,
                             matched_unscorable=0, uncomputable_rate_max=1.0,
                             live_pnl=None, bt_pnl=None,
                             fidelity_fraction=DEFAULT_FIDELITY_FRACTION,
                             min_live_pnl=DEFAULT_MIN_LIVE_PNL,
                             median_entry_fill_delta_ticks=None,
                             median_exit_fill_delta_ticks=None,
                             max_fill_delta_ticks=DEFAULT_MAX_FILL_DELTA_TICKS,
                             # #1174 (§3c): p95 of |per-leg fill delta| + the tail multiplier.
                             # None p95 (no scored samples) skips the tail guard, mirroring the
                             # median gate's None-skip. Kept positionally AFTER the existing #1166
                             # raw-median kwargs so all callers stay byte-compatible.
                             entry_fill_delta_p95_ticks=None,
                             exit_fill_delta_p95_ticks=None,
                             fill_delta_tail_mult=DEFAULT_FILL_DELTA_TAIL_MULT,
                             # #1166: raw (pre lag/anchor adjustment) medians — DISPLAY ONLY.
                             # The gate consumes the adjusted medians above; these ride into the
                             # reason string so an adjusted verdict is auditable against raw.
                             median_entry_fill_delta_ticks_raw=None,
                             median_exit_fill_delta_ticks_raw=None,
                             # #1178: min-matched floor on the #9b tail guard. Kept LAST so every
                             # positional caller stays byte-compatible. Below this floor the tail
                             # check is skipped (p95 stays a recorded diagnostic).
                             fill_delta_tail_min_matched=DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED,
                             # #1247: pure-anchored exit diagnostic and exit evidence split.
                             median_exit_fill_delta_ticks_adj=None,
                             exit_model_selected=None,
                             exit_model_evidence=None,
                             # #1248 (M1): bracket-outcome flip diagnostics + the separate
                             # flip-direction ASYMMETRY gate. Kept LAST so every positional
                             # caller stays byte-compatible; all default to the no-signal /
                             # no-gate values so a legacy caller behaves exactly as before.
                             bracket_flip_count=0,
                             bracket_flip_rate=None,
                             bracket_flip_bt_tp_live_sl=0,
                             bracket_flip_bt_sl_live_tp=0,
                             bracket_flip_direction_skew=None,
                             bracket_flip_unclassifiable_pairs=0,
                             bracket_flip_excluded=False,
                             bracket_flip_asymmetry_max=DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX,
                             bracket_flip_asymmetry_min_flips=(
                                 DEFAULT_BRACKET_FLIP_ASYMMETRY_MIN_FLIPS),
                             # #1393: unlike the #1178 tail floor, a below-floor median breach
                             # DEFERS rather than skips so insufficient evidence never certifies.
                             # Kept at the very end for positional-caller compatibility.
                             fill_delta_median_min_matched=(
                                 DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED),
                             # #1523: the wider bracket-outcome divergence diagnostics. Reported
                             # in every fill-delta verdict string; they gate nothing. Kept at the
                             # very end so every positional caller stays byte-compatible.
                             bracket_divergent_count=0,
                             bracket_divergent_rate=None,
                             bracket_divergent_live_leg_only=0,
                             bracket_divergence_excluded=False,
                             # #1523 (decision 2): centre-relative tail — p95(|delta - median|).
                             # ALWAYS reported in the tail-breach reason string beside the
                             # zero-anchored measure the gate reads; `fill_delta_tail_centered`
                             # is what switches which of the two the gate CONSUMES, and it is
                             # False by default so the deployed verdict is byte-identical.
                             # Kept at the very end so every positional caller stays compatible.
                             entry_fill_delta_p95_centered_ticks=None,
                             exit_fill_delta_p95_centered_ticks=None,
                             fill_delta_tail_centered=DEFAULT_FILL_DELTA_TAIL_CENTERED
                             ) -> (str, str):
    """
    Convert accumulated fidelity counts into a fail-safe execution_status verdict.

    `coverage` (issue #507) = matched / (matched + unmatched_bt). A seat below `coverage_min`
    DEFERS ('verifying') — it executed too small a share of the backtest's signals for the
    matched sample to be representative; a coverage gap is NOT a divergence and must never
    quarantine. `coverage`/`coverage_min` default to no-gate (1.0 / 0.0) so legacy positional
    callers are unchanged.

    `roll_intersected` (issue #507) is RECORDED as a bonus-confidence diagnostic but is NO LONGER
    a hard gate. Contract rolls are quarterly; hard-gating on one in every ~10-day window made a
    seat verifiable only ~2 weeks per quarter (on dora, no in-window roll -> every seat deferred
    regardless of fidelity). It stays in the signature for the recorded diagnostic / future use.
    """
    try:
        if t0 > 0:
            return ("quarantined",
                    f"quarantine: {t0} T0 fatal divergence(s) on matched trades — a T0 never rides through")

        needed_matched = max(HARD_MIN_MATCHED, int(min_matched))
        if matched < needed_matched:
            if match_staleness_days is not None:
                return ("verifying",
                        f"defer: matched trades {matched} below minimum {needed_matched} "
                        f"within {int(match_staleness_days)}d staleness window")
            return ("verifying", f"defer: matched trades {matched} below minimum {needed_matched}")
        # #1174 (§3b): seat-level regime (#3) and session (#4) counts are DEMOTED to diagnostics —
        # computed and recorded, no longer gating. Regime diversity is enforced at the ARCHETYPE
        # layer (archetype_verify.py: pooled_regimes >= 2), which is the correct place for it; a
        # single seat need not span N regimes to have FAITHFUL execution. `regimes`/`sessions` still
        # ride through into the result/reason so they remain watchable. (min_regimes/min_sessions
        # stay in the signature — dead but harmless — so all positional callers are byte-compatible.)
        # roll_intersected: recorded (see result/persist), intentionally NOT a defer gate (#507).
        if coverage < coverage_min:
            return ("verifying",
                    f"defer: backtest coverage {coverage:.3f} below minimum {coverage_min:.3f} "
                    f"(matched {matched} of pairable signals — coverage gap, not a divergence)")
        # unmatched_live gate (#507): extra live trades with no backtest counterpart are never
        # tier-classified, so they bypass the T0 check. A seat overtrading far beyond its backtest
        # DEFERS (can't classify unmapped trades -> never quarantine, never silently pass).
        live_denom = matched + int(unmatched_live)
        unmatched_live_rate = (int(unmatched_live) / live_denom) if live_denom > 0 else 0.0
        if unmatched_live_rate > unmatched_live_rate_max:
            return ("verifying",
                    f"defer: unmatched_live rate {unmatched_live_rate:.3f} above max "
                    f"{unmatched_live_rate_max:.3f} ({unmatched_live} live trades with no backtest "
                    f"counterpart — possible overtrading, cannot assess fidelity)")
        # unscorable-paired gate (#690 / #704 step 2): a paired round-trip whose live side is
        # single-leg (uncomputable) is BT-sanctioned (it time-paired a signal, so it is NOT
        # overtrading) but its price fidelity is unverifiable. A few are benign (transient fill-link
        # lag) and are simply excluded from scoring. But if a LARGE fraction of the seat's PAIRED
        # trades are unscorable, verifying on the scorable minority is a biased sample (the
        # unverifiable majority could be systematically diverging behind a linkage failure) -> DEFER
        # for a linker/human pass. Denominator is the seat's OWN paired trades in the scored window
        # (matched + matched_unscorable), NOT the raw 90d load — so old/sibling fills cannot dilute a
        # current systematic gap. Never quarantine (can't classify them); never silently pass.
        # #1174 (§3b): the unscorable-paired rate (#7) is DEMOTED to a diagnostic — it is a
        # sample-QUALITY signal (how many paired round-trips were single-leg/uncomputable), not a
        # live-vs-BT DIVERGENCE, so it no longer gates. Still computed and recorded so a seat whose
        # fill-linkage is degrading stays watchable. (uncomputable_rate_max stays in the signature —
        # dead but harmless — for positional-caller byte-compatibility.)
        paired_total = matched + int(matched_unscorable)
        unscorable_rate = (int(matched_unscorable) / paired_total) if paired_total > 0 else 0.0

        # #835 (H9): P&L-ORTHOGONAL execution-fidelity gate — restores a fidelity check the #736
        # realized-P&L gate cannot provide. The median SIGNED adverse fill delta (ticks) per leg is
        # measured on the fills DIRECTLY, so a seat whose fills systematically drift adverse (the
        # winner's-curse case: verifies on a favorable market streak while the fill process is
        # sloppy) exec_fails even when net P&L clears the floor/fraction. Symmetric per-trade slip
        # NOISE cancels in the median (the #718 false-fail class stays passing); only a drifted
        # CENTER beyond ±max_fill_delta_ticks on EITHER leg fails. #1174: this median gate + the
        # #9b tail guard below are now the CORE price-fidelity check (the #736 realized-P&L gate was
        # removed — fidelity, not performance). Skipped when medians are absent (no scored pairs /
        # legacy positional callers), so it never false-passes on missing evidence and keeps the old
        # positional API byte-compatible. Fail-CLOSED.
        def _fmt_leg(mixture, raw, adjusted=None):
            # #1166: show "mixture (raw X)" whenever a raw sibling exists and differs, so a
            # lag/anchor-adjusted verdict is auditable against the un-adjusted model in every
            # reason string. Falls back to the plain rendering otherwise.
            # #1245: also render the PURE-ADJUSTED sibling when it differs, so the gated model,
            # raw, and consistently-adjusted series appear together.
            if mixture is None:
                return "n/a"
            base = format(float(mixture), "+.2f")
            parts = []
            if raw is not None and abs(float(raw) - float(mixture)) > 1e-9:
                parts.append(f"raw {float(raw):+.2f}")
            if adjusted is not None and abs(float(adjusted) - float(mixture)) > 1e-9:
                parts.append(f"adj {float(adjusted):+.2f}")
            if parts:
                return f"{base}t ({' / '.join(parts)}t)"
            return f"{base}t"

        def _fmt_models():
            if exit_model_selected is None:
                return ""
            ev = ""
            if exit_model_evidence:
                try:
                    _b, _f, _u = exit_model_evidence
                    ev = f" [bracket {int(_b)}/flatten {int(_f)}/unresolved {int(_u)}]"
                except Exception:
                    ev = ""
            return f"; exit_model={exit_model_selected}{ev}"

        def _fmt_flips():
            # #1248: bracket-outcome flip summary, appended to EVERY fill-delta verdict string
            # (both breaches and the verified string). A flip is the one thing that can move a
            # p95 tail by tp_ticks + sl_ticks with perfect fills, so a reader triaging a tail
            # breach needs the flip count in the same sentence as the tail. `excl` records
            # whether the exclusion path was actually active for this run — without it, a
            # nightly comparison of the two paths cannot tell which one produced a line.
            parts = [f"bracket_flips {int(bracket_flip_count)}"]
            if bracket_flip_rate is not None:
                parts.append(f"rate {float(bracket_flip_rate):.3f}")
            if int(bracket_flip_count) > 0:
                parts.append(f"TP->SL {int(bracket_flip_bt_tp_live_sl)}/"
                             f"SL->TP {int(bracket_flip_bt_sl_live_tp)}")
                if bracket_flip_direction_skew is not None:
                    parts.append(f"skew {float(bracket_flip_direction_skew):.2f}")
            if int(bracket_flip_unclassifiable_pairs) > 0:
                parts.append(f"unclassifiable {int(bracket_flip_unclassifiable_pairs)}")
            parts.append("excluded" if bracket_flip_excluded else "not excluded")
            # #1523: the flip count alone understates the bracket-outcome population by ~10x on
            # this fleet (30 flips vs 352 divergent pairs), and it is the wider class that
            # explains why every median breach is favourable. A reader triaging a breach needs
            # both numbers in the same sentence, so this is appended to EVERY fill-delta verdict
            # string — including the verified one — exactly like the flip summary above.
            div = [f"bracket_divergent {int(bracket_divergent_count)}"]
            if bracket_divergent_rate is not None:
                div.append(f"rate {float(bracket_divergent_rate):.3f}")
            if int(bracket_divergent_count) > 0:
                div.append(f"live_leg_only {int(bracket_divergent_live_leg_only)}")
            div.append("excluded" if bracket_divergence_excluded else "not excluded")
            parts.append("; ".join(div))
            return "; ".join(parts)

        def _direction_word(value):
            # #1245: both fill-delta gates compare MAGNITUDE (abs), but the strings asserted
            # "adverse" unconditionally. Adverse orientation is defined where the deltas are
            # computed: positive = the live fill was WORSE than modeled. 8 of the 10 seats in
            # #1244 breach with FAVORABLE (negative) medians, so the old wording actively
            # misdirected triage. State the measured direction instead. This changes WORDING
            # ONLY — the symmetric test is correct and deliberately untouched (a seat filling
            # far better than backtest is still unpredicted by the backtest, and certification
            # is a claim about predictiveness).
            #
            # #1523 (decision 3) — "should a symmetric fidelity test stand at all, given it
            # fires 100% in the direction its own documentation says it exists to NOT catch?"
            # SETTLED YES, but the justification is now measured rather than assumed, and it is
            # NOT #1245's. #1245 kept the symmetric test while believing the favourable medians
            # were real price improvement. #1524 measured the pairs and refuted that: on the
            # production bench the SAME-LEG populations — the ones actually comparing two prices
            # for the same exit event — sit at a median of 0.00t (TP/TP 427 pairs -0.00t, SL/SL
            # 109 pairs -1.00t). Every favourable median came from rows where the two sides
            # resolved DIFFERENT exits, where the delta is not a fill-price difference at all.
            # There was never a fleet of seats filling 21 index points better than backtest.
            #
            # So this gate is a PREDICTIVENESS gate, stated deliberately: it asks "did the fill
            # land where the backtest said it would", and a two-sided answer is the only honest
            # one, because an unmodelled favourable divergence is exactly as much evidence that
            # the backtest does not predict this seat as an unmodelled adverse one. It is NOT an
            # adverse-slippage gate — adverse slippage is a strict subset of what it catches, and
            # naming it that way is what made #1244's triage read 8-of-10 favourable breaches as
            # a paradox. The remedy for a favourable breach is to find the divergence the model
            # is missing (#1524's exclusion path), never to make the test one-sided: a one-sided
            # test would certify a seat whose fills are wildly unpredicted so long as the surprise
            # happened to pay, which is the winner's-curse hazard #835 built this gate against.
            return "adverse" if float(value) > 0 else "favorable"

        for _leg, _median_delta in (("entry", median_entry_fill_delta_ticks),
                                    ("exit", median_exit_fill_delta_ticks)):
            if _median_delta is not None and abs(float(_median_delta)) > float(max_fill_delta_ticks):
                # #1393: do NOT copy #1178's tail-floor no-op here. The tail guard can safely
                # wait because this median gate still runs; skipping THIS gate would certify a
                # 10..19-pair breach with no fill-delta gate at all. The measured N=12 point-
                # median false-fire rate is ~17%, so defer until the center has 20 pairs.
                if matched < int(fill_delta_median_min_matched):
                    return ("verifying",
                            f"defer: median {_leg} fill delta {float(_median_delta):+.2f} ticks "
                            f"exceeds +/-{float(max_fill_delta_ticks):.2f} band on only {matched} "
                            f"matched trade(s), below the {int(fill_delta_median_min_matched)}-pair "
                            f"median-gate evidence floor — a below-floor median of this fleet's "
                            f"fill-delta distribution false-fires 12-19% of the time on a seat whose "
                            f"true median is inside the band (#1393 measured 18.70% at matched=10, "
                            f"12.40% at 20), so this is insufficient evidence "
                            f"to demote; accruing more pairs (P&L-orthogonal fidelity; "
                            f"entry {_fmt_leg(median_entry_fill_delta_ticks, median_entry_fill_delta_ticks_raw)} "
                            f"exit {_fmt_leg(median_exit_fill_delta_ticks, median_exit_fill_delta_ticks_raw, median_exit_fill_delta_ticks_adj)}{_fmt_models()}; "
                            f"{_fmt_flips()})")
                return ("exec_failed",
                        f"exec_failed: median {_leg} fill delta {float(_median_delta):+.2f} ticks "
                        f"exceeds +/-{float(max_fill_delta_ticks):.2f} band over {matched} matched "
                        f"trade(s) — consistent {_direction_word(_median_delta)} fill drift "
                        f"(P&L-orthogonal fidelity; "
                        f"entry {_fmt_leg(median_entry_fill_delta_ticks, median_entry_fill_delta_ticks_raw)} "
                        f"exit {_fmt_leg(median_exit_fill_delta_ticks, median_exit_fill_delta_ticks_raw, median_exit_fill_delta_ticks_adj)}{_fmt_models()}; "
                        f"{_fmt_flips()})")

        # #1174 (§3c) — fill-delta TAIL guard (#9b). The median gate above only catches a drifted
        # CENTER; a seat with a clean median but a fat adverse p95 tail (occasional large slippage)
        # is still an execution-fidelity break. This is the pure-fidelity replacement for the safety
        # the removed #736 realized-P&L gate provided. p95(|per-leg fill delta|) > tail_mult x band
        # on EITHER leg exec_fails. Absent per-leg p95 (no scored samples) skips it, mirroring the
        # median gate's None-skip — never a false fail/pass on missing evidence. Fail-CLOSED.
        # #1178: only gate on the tail when matched is large enough for p95 to describe a genuine
        # distribution tail. At small matched-N the p95 collapses onto the single worst fill, so one
        # outlier/linkage-artifact fill would exec_fail a clean-median seat. Below the floor the p95
        # remains recorded (result dict, entry/exit_fill_delta_p95_ticks) as a diagnostic — it is
        # simply not gated. The median gate above and coverage/unmatched-live gates already ran.
        # #1523 (decision 2): which tail measure the gate CONSUMES. Default (False) is the
        # zero-anchored p95 the gate has always read, so the deployed verdict is byte-identical.
        # With --fill-delta-tail-centered the gate reads p95(|delta - median|) instead — genuinely
        # independent of the centre the median gate above already owns and already returned on.
        # The two differ by at most |median| <= max_fill_delta_ticks by the time this line is
        # reachable, so this is a bounded re-anchoring, not an open-ended loosening; the measured
        # production consequence is zero seats moved (see DEFAULT_FILL_DELTA_TAIL_CENTERED).
        # NOTE the selection falls back to the zero-anchored value when the centred one is absent
        # (a legacy caller that never passed it): a centred None must SKIP nothing the deployed
        # gate would have caught, so the guard stays fail-closed on the evidence it does have.
        _tail_threshold = float(fill_delta_tail_mult) * float(max_fill_delta_ticks)
        _tail_active = matched >= int(fill_delta_tail_min_matched)
        _tail_centered = bool(fill_delta_tail_centered)

        def _tail_measure(_zero_anchored, _centered):
            if _tail_centered and _centered is not None:
                return _centered
            return _zero_anchored

        for _leg, _p95_zero, _p95_centered in (
                ("entry", entry_fill_delta_p95_ticks, entry_fill_delta_p95_centered_ticks),
                ("exit", exit_fill_delta_p95_ticks, exit_fill_delta_p95_centered_ticks)):
            _p95 = _tail_measure(_p95_zero, _p95_centered)
            if _tail_active and _p95 is not None and float(_p95) > _tail_threshold:
                # #1245: the p95 is taken over abs(x) (a MAGNITUDE tail, both directions), so it
                # cannot assert "adverse". Report the two-sided tail and let the signed medians
                # beside it carry the direction.
                _tail_median = (median_entry_fill_delta_ticks if _leg == "entry"
                                else median_exit_fill_delta_ticks)
                _tail_dir = ("" if _tail_median is None
                             else f", median {float(_tail_median):+.2f}t "
                                  f"({_direction_word(_tail_median)})")
                # #1523 (decision 2): report the OTHER tail measure beside the gating one, so the
                # first question a triager asks of a tail breach — "is this just the centre?" —
                # is answered on the line that failed the seat instead of needing a re-score.
                _tail_other = (_p95_centered if not _tail_centered else _p95_zero)
                _tail_other_label = ("centered" if not _tail_centered else "zero-anchored")
                _tail_alt = ("" if _tail_other is None
                             else f" [{_tail_other_label} {float(_tail_other):.2f}t]")
                return ("exec_failed",
                        f"exec_failed: {_leg} fill-delta p95 {float(_p95):.2f} ticks{_tail_alt} "
                        f"exceeds "
                        f"{float(fill_delta_tail_mult):.1f}x band ({_tail_threshold:.1f}) over "
                        f"{matched} matched trade(s) — fat two-sided fill-delta tail"
                        f"{_tail_dir} (P&L-orthogonal "
                        f"fidelity; median entry "
                        f"{_fmt_leg(median_entry_fill_delta_ticks, median_entry_fill_delta_ticks_raw)} "
                        f"exit {_fmt_leg(median_exit_fill_delta_ticks, median_exit_fill_delta_ticks_raw, median_exit_fill_delta_ticks_adj)}{_fmt_models()}; "
                        f"{_fmt_flips()})")

        # #1248 (M1) — flip-direction ASYMMETRY gate, deliberately SEPARATE from the fill-delta
        # metrics above. Excluding flips from the fill-delta arrays makes those gates strictly
        # MORE PERMISSIVE, so the flip rate must not simply be discarded: it is how you would
        # detect a genuine execution defect that CAUSES wrong-bracket hits (a stop placed at the
        # wrong offset looks exactly like a high flip rate). A SYMMETRIC split is ordinary
        # strategy variance; a ONE-SIDED one — live systematically hitting stops where the
        # backtest hits targets — is not.
        #
        # `bracket_flip_asymmetry_max` is None by default, so this is a RECORDED DIAGNOSTIC and
        # the gate is inert. The threshold must come from the labeled set, and #1248 explicitly
        # requires it be "justified from the labeled set rather than invented". Eyeballing a
        # number off a dry-run cohort is precisely how #1197 reached a confident wrong
        # conclusion. Fail-CLOSED once a threshold IS set; no-op until then.
        #
        # The labeled set now EXISTS: #1256 shipped the corpus, #1257 wrote the first real
        # calibration row, and #1258 published the per-seat mechanism report. The flip-ONLY
        # counterfactual this comment used to call for — scored by
        # scripts/score_bracket_flip_exclusion.py, docs/forward-testing/
        # 1248-bracket-flip-exclusion-counterfactual.md — says NO on both open questions:
        #   * flip-only exclusion's own false-positive rate is 0.15 (3/20), still over the 0.05
        #     SLO, so `--bracket-flip-exclusion` STAYS off by default.
        #   * only 2 of 43 labeled seats clear `bracket_flip_asymmetry_min_flips`, and both are
        #     close to symmetric (skew 0.53, 0.62) — no seat demonstrates the one-sided signature
        #     this gate exists to catch, so there is no labeled case to calibrate a threshold
        #     against. `bracket_flip_asymmetry_max` STAYS None.
        # Both are snapshots of the current corpus, not permanent verdicts — re-run that script
        # against a fresh vintage before revisiting either default, rather than eyeballing a
        # number the way #1197 did.
        if (bracket_flip_asymmetry_max is not None
                and int(bracket_flip_count) >= int(bracket_flip_asymmetry_min_flips)
                and bracket_flip_direction_skew is not None
                and float(bracket_flip_direction_skew) > float(bracket_flip_asymmetry_max)):
            _skew_dir = ("live hitting STOPS where backtest hits TARGETS"
                         if int(bracket_flip_bt_tp_live_sl) >= int(bracket_flip_bt_sl_live_tp)
                         else "live hitting TARGETS where backtest hits STOPS")
            return ("exec_failed",
                    f"exec_failed: bracket-flip direction skew "
                    f"{float(bracket_flip_direction_skew):.2f} exceeds max "
                    f"{float(bracket_flip_asymmetry_max):.2f} over "
                    f"{int(bracket_flip_count)} flip(s) — one-sided bracket divergence "
                    f"({_skew_dir}), the signature of a mis-placed bracket offset rather than "
                    f"ordinary strategy variance ({_fmt_flips()})")

        # #1174 (§3a): the #736 realized-P&L gate (net-P&L floor #10 + edge-capture fraction #11)
        # and the legacy t1_rate tick-band gate are REMOVED. Verification answers FIDELITY only —
        # "does live execute like the backtest?" — and a seat that never fatally diverges (T0),
        # executes a faithful COUNT of trades in both directions (coverage / unmatched_live), and
        # whose fill PRICES match the backtest in center (median) AND tail (p95) is execution-
        # verified regardless of whether it was profitable. PROFITABILITY is decided later, at
        # strategy SELECTION (pick backtested strategies within a certified archetype by their
        # BACKTEST metrics). live_pnl / bt_pnl / t1_rate / T2 remain COMPUTED and RECORDED as
        # non-gating diagnostics (valuable for selection + debugging); the gate no longer reads them.
        t1_rate = (t1 / matched) if matched else 0.0  # recorded diagnostic only.
        return ("execution_verified",
                f"execution_verified: fidelity gates passed (matched {matched}, coverage "
                f"{coverage:.3f}, unmatched_live_rate {unmatched_live_rate:.3f}, entry Δ "
                # #1245: the VERIFIED-seat string needs the three-model rendering most. A seat
                # that PASSES while one model zeroes a large divergence (seat 461: exit Δ +0.00t
                # with raw -25.06t) is exactly the masked-false-pass class #1247 has to surface,
                # and the pure-adjusted median is what identifies which model did the masking.
                f"{_fmt_leg(median_entry_fill_delta_ticks, median_entry_fill_delta_ticks_raw)}, exit Δ "
                f"{_fmt_leg(median_exit_fill_delta_ticks, median_exit_fill_delta_ticks_raw, median_exit_fill_delta_ticks_adj)}; "
                # #1248: the VERIFIED string carries the flip summary too — a seat that
                # graduates BECAUSE flips were excluded must say so on the line that graduates
                # it, or the exclusion is an invisible loosening of a money-path promotion gate.
                f"{_fmt_flips()}; "
                f"regimes {regimes}/sessions {sessions}/t1_rate {t1_rate:.3f}/live_pnl {live_pnl}/"
                f"bt_pnl {bt_pnl} recorded, non-gating{_fmt_models()})")
    except Exception as exc:
        return ("verifying", f"defer: verdict computation error: {exc}")


# ═══════════════════════════════════════════════════════════════════════════════
# DB and reconstruction
# ═══════════════════════════════════════════════════════════════════════════════

def _row_get(row, key, default=None):
    try:
        return row._mapping.get(key, default)
    except Exception:
        pass
    try:
        return row.get(key, default)
    except Exception:
        pass
    try:
        return getattr(row, key)
    except Exception:
        return default


def _resolve_exit_model(first_row, exit_fills):
    """#1247: identify WHICH physical exit order actually filled, from data — never from
    which number is kinder.

    * BRACKET  — the exit fill's order_id matches the position's stop or take-profit order.
                 NT ATM bracket offsets anchor to the ACTUAL entry fill, so the exit
                 mechanically inherits the entry drift -> the ANCHORED reference is correct.
    * ABSOLUTE — the exit fill's order_id resolves and matches NEITHER bracket leg
                 (session-close flatten / signal exit) -> the RAW reference is correct.
    * UNRESOLVED — identity cannot be established (no bracket ids recorded on the position,
                 or an exit fill carries no order_id). FAIL-CLOSED: treated as ABSOLUTE by
                 the caller, i.e. the reference that grants NO slack. Never "whichever
                 number is smaller".
    """
    try:
        stop_id = _row_get(first_row, "stop_order_id")
        tp_id = _row_get(first_row, "take_profit_order_id")
        bracket_ids = {str(x) for x in (stop_id, tp_id) if x is not None and str(x) != ""}
        if not bracket_ids:
            return "unresolved"
        if not exit_fills:
            return "unresolved"
        order_ids = [_row_get(f, "fill_order_id") for f in exit_fills]
        if any(o is None or str(o) == "" for o in order_ids):
            return "unresolved"
        if any(str(o) in bracket_ids for o in order_ids):
            return "bracket"
        return "absolute"
    except Exception:
        # Legacy/unit-test rows can lack the new SELECT columns. Missing identity is never
        # allowed to grant bracket slack or crash reconstruction.
        return "unresolved"


def _epoch_seconds(ts) -> Optional[float]:
    try:
        if ts is None:
            return None
        if hasattr(ts, "timestamp"):
            val = ts.timestamp()
            return float(val) if math.isfinite(float(val)) else None
        return float(ts)
    except Exception:
        return None


#: #1544 gate-version column presence, probed once per process. None = not yet probed.
#: A checkout running ahead of migrate_2026-08-10_1544_gate_version_rescore.sql must keep
#: scoring exactly as before rather than failing every persist on an unknown column, so this
#: fails toward "do not stamp" on any probe error.
_GATE_VERSION_COLUMN_PRESENT = None


def _has_gate_version_column(db) -> bool:
    global _GATE_VERSION_COLUMN_PRESENT
    if _GATE_VERSION_COLUMN_PRESENT is None:
        from sqlalchemy import text
        try:
            _GATE_VERSION_COLUMN_PRESENT = bool(db.execute(text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name='live_strategies' AND column_name='execution_gate_version'"
            )).scalar())
        except Exception:
            _GATE_VERSION_COLUMN_PRESENT = False
    return _GATE_VERSION_COLUMN_PRESENT


def _persist(db, sid, current_status, verdict, t0, t1, t2, matched, unmatched_bt, unmatched_live,
             regimes, pnl_gap, fail_reason, dry_run, evidence_entry_model=None,
             regime_labels=None, source_identity=None):
    if dry_run or db is None:
        return
    if current_status == "grandfathered":
        return

    from sqlalchemy import text

    # Verified bench anchors now keep accruing evidence. Recheck the entire scored
    # identity at write time: a promotion, rotation, or session edit during a long
    # rescore must never receive the old anchor's verdict (including a passing one).
    anchor_where = ""
    anchor_params = {}
    if current_status == "execution_verified":
        if not source_identity or any(k not in source_identity for k in ANCHOR_IDENTITY_FIELDS):
            raise RuntimeError("verified anchor refresh requires its scored identity")
        anchor_where = (
            " AND role='bench' AND is_enabled=true AND execution_status='execution_verified'"
            " AND COALESCE(inherited_status,'') <> 'inherited_from_archetype'"
        )
        for field in ANCHOR_IDENTITY_FIELDS:
            anchor_where += f" AND {field} IS NOT DISTINCT FROM :anchor_{field}"
            anchor_params[f"anchor_{field}"] = source_identity[field]

    def _guard(res):
        rc = getattr(res, "rowcount", None)
        if rc is None:
            if current_status == "execution_verified":
                raise RuntimeError("verified anchor refresh returned unknown rowcount")
            print(f"⚠ execution_verify: UPDATE on live_strategy {sid} returned unknown rowcount — cannot verify single-row write")
        elif rc != 1:
            raise RuntimeError(f"execution_verify: scoped UPDATE on live_strategy {sid} touched {rc} rows (expected exactly 1)")

    if current_status == "pending" and verdict != "pending":
        res = db.execute(
            text("UPDATE live_strategies SET execution_status='verifying' WHERE id=:sid"),
            {"sid": sid},
        )
        _guard(res)
    elif verdict == "execution_verified" and current_status in ("exec_failed", "quarantined"):
        # #1173: exec_failed / quarantined are terminal-fail states that the FT-pipeline transition
        # guard (migrate_2026-06-16_session_aware_verification_guard.sql) allows to leave ONLY via
        # 'verifying' — a direct exec_failed/quarantined -> execution_verified write is ILLEGAL by
        # design and makes the guard RAISE, rolling back the whole per-seat commit so the recovered
        # verdict is discarded every run. When a gate-logic correction (#1166/#1168, and any future
        # one) recomputes a previously-failed seat as execution_verified, walk it through the legal
        # intermediate 'verifying' transition first (exec_failed/quarantined -> verifying is
        # permitted), then the final verifying -> execution_verified write below completes the legal
        # path in the same transaction. (A currently-exec_failed/quarantined seat is by construction
        # NOT role='live'+is_enabled — the cross-product invariant forbids that state — so the
        # intermediate 'verifying' write never trips the edge_validated cross-product check.)
        res = db.execute(
            text("UPDATE live_strategies SET execution_status='verifying' WHERE id=:sid"),
            {"sid": sid},
        )
        _guard(res)

    verified_at = datetime.now().replace(tzinfo=None) if verdict == "execution_verified" else None
    # #1544: stamp the gate generation that produced this verdict. Without it, a verdict whose
    # evidence later ages out is unattributable — you cannot tell whether it was written by a
    # gate we still believe in or by one that has since been removed/recalibrated, which is what
    # made every exec_failed row a permanent, unrevisitable block. Column-presence is probed once
    # per process so a checkout running ahead of the migration keeps scoring unchanged rather
    # than failing every write on an unknown column.
    _gate_set = ", execution_gate_version=:gv" if _has_gate_version_column(db) else ""
    res = db.execute(
        text(
            "UPDATE live_strategies SET execution_status=:s, t0_count=:t0, "
            "t1_count=:t1, t2_count=:t2, matched_trades=:m, unmatched_bt=:ubt, unmatched_live=:ulive, "
            # #1517: regime_buckets_seen is written UNCONDITIONALLY alongside regime_buckets_covered,
            # from the same recomputed set, so the two can never disagree. Preserving stale labels
            # when the recomputed set is empty would let a seat's union exceed its own count — a
            # phantom regime the evidence no longer supports.
            "regime_buckets_covered=:r, regime_buckets_seen=:rls, pnl_gap=:pg, fail_reason=:fr, "
            "execution_verified_at=:va, "
            "evidence_entry_model=CASE WHEN :eem IS NULL THEN evidence_entry_model ELSE :eem END "
            + _gate_set +
            " WHERE id=:sid" + anchor_where
        ),
        {
            "sid": sid,
            "s": verdict,
            "t0": t0,
            "t1": t1,
            "t2": t2,
            "m": matched,
            "ubt": unmatched_bt,
            "ulive": unmatched_live,
            "r": regimes,
            "rls": encode_regime_labels(decode_regime_labels(regime_labels)),
            "pg": pnl_gap,
            "fr": fail_reason,
            "va": verified_at,
            # Only a counterfactual that actually ran may name its evidence model.
            "eem": evidence_entry_model,
            "gv": EXECUTION_GATE_VERSION,
            **anchor_params,
        },
    )
    _guard(res)


def _effective_window_start(window_start, reset_at):
    """#530: floor the scorer's rolling window at the per-seat evidence epoch.

    execution_evidence_reset_at is stamped by the verification guard trigger on any
    winner_id/sim_account_id change (the moment the seat's accrued live fills stop belonging
    to its current strategy). The scorer RECOMPUTES the verdict from live_positions over
    the #589 staleness load span and overwrites the stored counts; without this floor a re-pointed
    seat (the #530 two-write exploit OR the blessed #520-4 re-verify) would re-accrue the NEW
    winner's verdict from the OLD winner's fills still inside that rolling window. Returns the
    later of window_start and the epoch date, so only post-swap fills count. A NULL epoch (the
    common case — identity never changes via app code) leaves window_start unchanged.
    """
    if reset_at is None:
        return window_start
    epoch_date = reset_at.date() if hasattr(reset_at, "date") else reset_at
    return max(window_start, epoch_date)


def _load_live_roundtrips(db, sid, window_start_date, *, winner_id=None, cross_seat=False,
                          session_start=None, session_end=None, trading_days=None,
                          exclude_pre_session_test=False, reset_after=None):
    """
    Load live round trips from nt_executions as ground truth.

    Assumption: position-open = earliest entry-side fill, position-close = latest
    exit-side fill; quantity-weighted averages are used when multiple same-side
    fills exist. Each leg must reconcile exactly to abs(position.quantity), or
    the trade is uncomputable so the caller can error-defer.

    #666 CROSS-SEAT mode: by default (cross_seat=False) fills are scoped to THIS seat's
    own live_strategy_id — byte-identical to the historical behaviour. When cross_seat=True
    (and a winner_id is supplied), fills are unioned across EVERY seat running the SAME
    winner_id — enabled OR disabled (the useful history for a freshly enrolled bench seat
    lives in disabled deduped sibling enrollments; see the SQL comment) — so the bench seat
    immediately inherits the full fill history of a sibling running the identical strategy on
    the identical instrument (instrument is functionally determined by winner_id). The
    backtest counterfactual is account-agnostic on direction/timing/price;
    the one account-specific axis — contract size — is preserved per source seat via the
    `source_contract_size` column -> each round-trip's `expected_size` (consumed by
    classify_trade_tier so a sibling correctly trading ITS configured size is not false-T0'd).

    Per-sibling reset flooring: each sibling contributes only fills at/after ITS OWN
    execution_evidence_reset_at (#530), so a sibling re-pointed at this winner mid-window
    cannot leak its prior strategy's fills into this verdict. The caller passes the UN-floored
    staleness base as window_start_date in cross-seat mode; the per-sibling reset clause does
    all the flooring, including the current seat's own epoch.
    """
    from sqlalchemy import text

    fill_filter = "AND COALESCE(ne.classification, '') <> 'pre_session_test' " if exclude_pre_session_test else ""

    if cross_seat and winner_id is not None:
        rows = db.execute(
            text(
                "SELECT lp.id AS position_id, lp.quantity AS position_quantity, "
                "lp.opened_at AS opened_at, lp.closed_at AS closed_at, "
                "ne.nt_time AS nt_time, ne.side AS side, ne.price AS price, "
                "ne.quantity AS fill_quantity, sib.contract_size AS source_contract_size, "
                "ne.order_id AS fill_order_id, "
                "lp.stop_order_id AS stop_order_id, "
                "lp.take_profit_order_id AS take_profit_order_id "
                "FROM nt_executions ne "
                "JOIN live_positions lp ON ne.matched_position_id = lp.id "
                "JOIN live_strategies sib ON lp.live_strategy_id = sib.id "
                # Union across EVERY seat on the same winner_id (the current seat is included via
                # its own winner_id; :sid kept explicit as a belt-and-suspenders guarantee).
                # NB: is_enabled is intentionally NOT filtered. The issue proposed enabled-only,
                # but a live diagnosis of dora showed the useful fill history for a freshly
                # enrolled bench seat lives in DISABLED deduped sibling enrollments of the SAME
                # winner (e.g. seat 318's siblings 284+306 = 49 fills, all is_enabled=false). The
                # enabled-only filter made the feature inert. Execution fidelity is a property of
                # a winner's historical fills vs its backtest — identical strategy/params/
                # instrument => identical counterfactual — and is independent of whether a sibling
                # is currently enabled, so a disabled sibling's past fills are valid evidence. The
                # per-sibling reset-epoch clause below still excludes any pre-repoint fills.
                #
                # SESSION IDENTITY (Forge CRITICAL #2): a sibling on the same winner but a DIFFERENT
                # session window would contribute fills taken in a session the current seat never
                # trades; those pair against boundary BT entries and score as matched/T1 BEFORE the
                # #590 off-session filter (which only drops UNMATCHED off-session BT) -> false-verify.
                # Same-winner siblings normally share best_session, but per-seat session_start/
                # session_end/trading_days can diverge, so restrict the winner-union to siblings whose
                # session columns MATCH the current seat (IS NOT DISTINCT FROM handles NULLs). The
                # current seat (sib.id = :sid) is ALWAYS included regardless of its own session.
                "WHERE (sib.id = :sid OR (sib.winner_id = :winner_id "
                "       AND sib.session_start IS NOT DISTINCT FROM :cur_ss "
                "       AND sib.session_end IS NOT DISTINCT FROM :cur_se "
                "       AND sib.trading_days IS NOT DISTINCT FROM :cur_td)) "
                "AND lp.opened_at >= :start "
                + fill_filter +
                # per-sibling evidence epoch: a re-pointed sibling contributes only post-swap fills.
                "AND (sib.execution_evidence_reset_at IS NULL "
                "     OR lp.opened_at >= sib.execution_evidence_reset_at) "
                "ORDER BY lp.id, ne.nt_time"
            ),
            {"sid": sid, "winner_id": winner_id, "start": window_start_date,
             "cur_ss": session_start, "cur_se": session_end, "cur_td": trading_days},
        ).fetchall()
    else:
        rows = db.execute(
            text(
                "SELECT lp.id AS position_id, lp.quantity AS position_quantity, "
                "lp.opened_at AS opened_at, lp.closed_at AS closed_at, "
                "ne.nt_time AS nt_time, ne.side AS side, ne.price AS price, "
                "ne.quantity AS fill_quantity, "
                "ne.order_id AS fill_order_id, "
                "lp.stop_order_id AS stop_order_id, "
                "lp.take_profit_order_id AS take_profit_order_id "
                "FROM nt_executions ne "
                "JOIN live_positions lp ON ne.matched_position_id = lp.id "
                "WHERE lp.live_strategy_id = :sid AND lp.opened_at >= :start "
                "AND (:reset_after IS NULL OR lp.opened_at >= :reset_after) "
                + fill_filter +
                "ORDER BY lp.id, ne.nt_time"
            ),
            {"sid": sid, "start": window_start_date, "reset_after": reset_after},
        ).fetchall()

    grouped = {}
    for row in rows:
        pid = _row_get(row, "position_id")
        grouped.setdefault(pid, []).append(row)

    trades = []
    for pid, fills in grouped.items():
        first = fills[0]
        qty = _row_get(first, "position_quantity")
        try:
            pos_qty = int(qty)
        except Exception:
            pos_qty = 0
        if isinstance(qty, bool) or pos_qty == 0 or qty != pos_qty:
            pos_qty = 0
        action = "Buy" if pos_qty > 0 else "Sell"
        exit_side = "Sell" if action == "Buy" else "Buy"
        position_opened_at = _row_get(first, "opened_at")
        position_closed_at = _row_get(first, "closed_at")
        expected_fill_qty = abs(pos_qty)

        def _valid_leg(side):
            """Return (weighted_price, fills), or None for corrupt/incomplete evidence."""
            if expected_fill_qty <= 0:
                return None
            total_q = 0
            total_pxq = 0.0
            leg_fills = []
            for fill in fills:
                # issue #505: nt_executions.side is recorded as Long/Short on this schema
                # (NT vocabulary), but `side` here is the Buy/Sell action derived from the
                # position quantity. Compare on the normalized buy/sell axis (Long==Buy,
                # Short==Sell, and Buy/Sell accepted directly) so the open-leg and close-leg
                # fills are actually found. Without this every fill was dropped -> entry and
                # exit prices both None -> every round-trip uncomputable -> no verdict ever.
                if _norm_side(_row_get(fill, "side")) != _norm_side(side):
                    continue
                price = _row_get(fill, "price")
                fill_qty = _row_get(fill, "fill_quantity")
                if not _is_finite_number(price):
                    return None
                # A malformed/non-positive/non-integral fill quantity poisons the whole leg.
                # Silently defaulting to 1 (SFH-2) would mis-weight the average and could nudge
                # a borderline T2 into the T1 band — a false pass on bad data.
                try:
                    fq = int(fill_qty)
                except Exception:
                    return None
                if isinstance(fill_qty, bool) or fq <= 0 or fill_qty != fq:
                    return None
                total_q += fq
                total_pxq += float(price) * fq
                leg_fills.append(fill)
            # A complete-looking position with either too few or too many linked contracts is
            # corrupt ground truth. Do not average it into an apparently usable price.
            if total_q != expected_fill_qty:
                return None
            return total_pxq / total_q, leg_fills

        entry_leg = _valid_leg(action)
        exit_leg = _valid_leg(exit_side)
        exit_model = _resolve_exit_model(first, exit_leg[1]) if exit_leg is not None else "unresolved"
        uncomputable = entry_leg is None or exit_leg is None
        entry_price = entry_leg[0] if entry_leg is not None else None
        exit_price = exit_leg[0] if exit_leg is not None else None
        if not uncomputable:
            entry_times = [_row_get(fill, "nt_time") for fill in entry_leg[1]]
            exit_times = [_row_get(fill, "nt_time") for fill in exit_leg[1]]
            # nt_time is authoritative when available. The live_positions values are retained
            # only as a safe fallback for malformed/missing timestamps in legacy evidence.
            opened_at = min(entry_times) if all(ts is not None for ts in entry_times) else position_opened_at
            closed_at = max(exit_times) if all(ts is not None for ts in exit_times) else position_closed_at
        else:
            # Keep the stored timestamps only so existing pairing/uncomputable accounting can
            # retain this evidence; `uncomputable` prevents it from ever being scored.
            opened_at = position_opened_at
            closed_at = position_closed_at
        # Naive-UTC date is the non-wrap default; compute_seat_verdict RE-KEYS this (and the BT
        # side) via the shared session-aware src.live.session.session_date so a cross-midnight
        # (ASIA) session's legs pair (#629). Byte-identical for non-wrap sessions.
        session_date = opened_at.date() if hasattr(opened_at, "date") else None
        # #666: in cross-seat mode each fill row carries its SOURCE seat's contract_size; the
        # round-trip's expected_size is that seat's configured contract qty so classify_trade_tier
        # scores size fidelity against the seat the fill belongs to. None in single-seat mode
        # (column not selected) -> classify falls back to the BT counterfactual size (unchanged).
        expected_size = None
        if cross_seat:
            expected_size = _expected_contract_qty(_row_get(first, "source_contract_size"))
        trades.append({
            "opened_at": opened_at,
            "closed_at": closed_at,
            "action": action,
            "size": abs(pos_qty),
            "expected_size": expected_size,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "exit_model": exit_model,
            "session_date": session_date,
            "uncomputable": uncomputable,
        })

    return trades


# ═══════════════════════════════════════════════════════════════════════════════
# Backtest orchestration
# ═══════════════════════════════════════════════════════════════════════════════

def _defer_result(db, seat, args, reason, is_error_defer=False):
    # is_error_defer distinguishes a SYSTEMIC break (config/loader/data error — counts toward
    # the error-defer alarm) from a BENIGN defer (no trades / sparse cohort / incomplete
    # round-trip — normal and must NOT trip the alarm). Default benign; callers pass True only
    # for genuine errors (SFH-1: the old default=True false-fired the alarm on sparse cohorts).
    sid = _row_get(seat, "id")
    current_status = _row_get(seat, "execution_status")
    # If the primary _persist failed mid-way (e.g. _guard raised after the pending->verifying
    # UPDATE but before the main UPDATE), the session holds this seat's orphan partial write.
    # Under per-seat commit the session only ever holds the CURRENT seat's uncommitted work,
    # so roll back to clear any partial before writing the clean defer state — otherwise main's
    # per-seat commit would persist the orphan. No-op on the common benign-defer paths (no
    # prior write). Skipped under dry-run (nothing was written). See Forge MED, issue #512.
    if db is not None and not getattr(args, "dry_run", False):
        try:
            db.rollback()
        except Exception:
            pass
    try:
        # #1142: unmatched counts stay NULL here — this defer never computed a
        # backtest signal set, and a 0 would read downstream as a VERIFIED
        # zero-opportunity window rather than as absent evidence.
        _persist(db, sid, current_status, "verifying", 0, 0, 0, 0, None, None, 0, 0.0,
                 reason, args.dry_run, source_identity=_anchor_identity(seat))
    except Exception as exc:
        reason = f"{reason}; persist error: {exc}"
    return {
        "id": sid,
        "status": "verifying",
        "reason": reason,
        "t0": 0,
        "t1": 0,
        "t2": 0,
        "matched": 0,
        "unmatched_bt": 0,
        "unmatched_live": 0,
        "coverage": 0.0,
        "regimes": 0,
        # #1517: an explicit None (not an absent key) so a deferred run CLEARS any stale
        # persisted labels in lockstep with regimes=0 — the two must never disagree.
        "regime_labels": None,
        "pnl_gap": 0.0,
        "is_error_defer": is_error_defer,
    }


def _defer_result_dict(seat, reason, is_error_defer=False):
    sid = _row_get(seat, "id")
    current_status = _row_get(seat, "execution_status")
    return {
        "id": sid,
        "current_status": current_status,
        "source_identity": _anchor_identity(seat),
        "status": "verifying",
        "reason": reason,
        "t0": 0,
        "t1": 0,
        "t2": 0,
        "matched": 0,
        "unmatched_bt": 0,
        "unmatched_live": 0,
        "coverage": 0.0,
        "regimes": 0,
        # #1517: an explicit None (not an absent key) so a deferred run CLEARS any stale
        # persisted labels in lockstep with regimes=0 — the two must never disagree.
        "regime_labels": None,
        "pnl_gap": 0.0,
        "is_error_defer": is_error_defer,
    }


ANCHOR_IDENTITY_FIELDS = (
    "winner_id", "sim_account_id", "contract_size", "session_start", "session_end", "trading_days",
    "execution_evidence_reset_at", "session_entry_model", "entry_timing_mode",
)


def _anchor_identity(seat):
    return {field: _row_get(seat, field) for field in ANCHOR_IDENTITY_FIELDS}


def persist_seat_result(db, result, args) -> None:
    sid = result["id"]
    current_status = result.get("current_status")
    if result["status"] == "verifying" and str(result.get("reason", "")).startswith("defer:"):
        # Rollback any partial write from this session before persisting the defer verdict
        # (issue #512: guard against orphan partial state if the prior UPDATE in this session
        # failed mid-way). The rollback is the actual orphan-clear; we then write the REAL
        # computed values so progress tracking accumulates across nightly runs.
        if db is not None and not getattr(args, "dry_run", False):
            try:
                db.rollback()
            except Exception:
                pass
        _persist(db, sid, current_status, "verifying",
                 result.get("t0", 0), result.get("t1", 0), result.get("t2", 0),
                 result.get("matched", 0), result.get("unmatched_bt"), result.get("unmatched_live"),
                 result.get("regimes", 0),
                 result.get("pnl_gap", 0.0),
                 result["reason"], args.dry_run,
                 result.get("evidence_entry_model"),
                 result.get("regime_labels"), result.get("source_identity"))
        return

    _persist(
        db, sid, current_status, result["status"], result["t0"], result["t1"],
        result["t2"], result["matched"], result.get("unmatched_bt"), result.get("unmatched_live"),
        result["regimes"], result["pnl_gap"],
        result["reason"], args.dry_run,
        result.get("evidence_entry_model"),
        result.get("regime_labels"),
        result.get("source_identity"),
    )


def _normalize_time_series(series):
    import pandas as pd
    converted = pd.to_datetime(series, errors="coerce", utc=True)
    try:
        return converted.dt.tz_convert(None)
    except (TypeError, AttributeError):
        return converted


def _load_session_closes(instrument_id, session_dates, keying_session=None):
    """Map each wanted session_date -> list of 1m Close prices for regime classification (#507).

    Was previously hardcoded to [] in verify_seat, so classify_session_regime always returned
    low_vol and regimes was always 1 (execution_verified unreachable). Uses the backtest's own
    bar source (src.data.loader.DataLoader) so the recorded regime reflects the same market data
    the counterfactual saw.

    #629: bars MUST be keyed by the SAME shared src.live.session.session_date used for the live and
    backtest legs, or the regime bars and the re-keyed sessions live in different key-spaces. For a
    cross-midnight (ASIA) session the post-UTC-midnight tail bars file under the NEXT UTC date, so a
    naive `idx.date` key would drop them from the session-START bucket -> truncated/empty closes ->
    regime silently degrades to low_vol (or trips the all-sessions-blackout error-defer). For a
    non-wrap session (or keying_session=None) this stays the exact naive-UTC `idx.date` keying — the
    helper returns instant.date() there — so behavior is byte-identical.

    Fail-safe by contract: any import/load/slice failure returns {} so callers fall back to []
    (degenerate low_vol) — it never raises and never fabricates bars (NaN closes are dropped).
    """
    out = {}
    wanted = set(session_dates)
    if not wanted:
        return out
    symbol = str(instrument_id).split(".")[0]
    try:
        from src.data.loader import DataLoader
        df = DataLoader().get_data(symbol)
        if df is None or getattr(df, "empty", True) or "Close" not in df.columns:
            # Genuine load failure (no frame / no Close) — NOT a benign per-date empty slice.
            # WARN loudly so a data-integrity issue is visible (verify_seat converts a TOTAL
            # blackout into an is_error_defer; this surfaces the cause).
            print(f"WARN: execution_verify regime bars unavailable for {symbol} "
                  f"(no data or missing Close column) — regime degrades to low_vol")
            return out
        idx = df.index
        try:
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
        except (TypeError, AttributeError):
            pass
        import pandas as pd
        sub = df.copy()
        sub["_utc_date"] = idx.date
        wrap = keying_session is not None and keying_session.start_time > keying_session.end_time
        if wrap:
            # #629: ASIA wrap — a session-START date D draws bars from UTC date D (evening) AND D+1
            # (post-midnight tail). Pre-slice to those UTC dates (bounds the per-bar pass to the
            # relevant sessions, never the full multi-year frame), then key each bar by the SAME
            # scalar session_date helper the legs use -> zero key-space drift, DST-safe (the helper
            # does pure calendar-day arithmetic, not a 24h datetime subtraction).
            from src.live.session import session_date as _session_date_key
            candidate_utc = set(wanted) | {d + timedelta(days=1) for d in wanted}
            sub = sub[sub["_utc_date"].isin(candidate_utc)]
            sub["_session_date"] = [
                _session_date_key(ts, keying_session)
                for ts in pd.DatetimeIndex(sub.index).to_pydatetime()
            ]
        else:
            sub["_session_date"] = sub["_utc_date"]
        sub = sub[sub["_session_date"].isin(wanted)]
        for session_date, grp in sub.groupby("_session_date"):
            closes = [float(c) for c in grp["Close"].to_numpy() if c == c]
            if closes:
                out[session_date] = closes
    except Exception as exc:
        print(f"WARN: execution_verify regime bars load failed for {symbol}: {exc} "
              f"— regime degrades to low_vol")
        return {}
    return out


_REGIME_BASELINE_CACHE = {}


def _load_regime_baseline_stds(instrument_id, window_days=REGIME_BASELINE_DAYS,
                               min_bars_per_session=120, keying_session=None):
    """Per-session 1m return-stds for `instrument_id` over a trailing window (#1095).

    Returns [] on ANY failure so classify_session_regime falls back to the absolute thresholds.

    Memoized per (symbol, window, floor, session key) for the life of the process: a nightly run scores
    O(100) seats and the bench concentrates on a handful of roots, so without the cache this
    would re-load and re-group the same multi-year frame once per seat. A [] result is cached
    too — a symbol whose frame is missing stays missing for the run, and re-probing it would
    just re-print the same WARN per seat.
    """
    try:
        symbol = str(instrument_id).split(".")[0]
    except Exception:
        return []
    try:
        session_identity = (
            getattr(keying_session, "name", None),
            getattr(keying_session, "start_time", None),
            getattr(keying_session, "end_time", None),
        ) if keying_session is not None else None
        hash(session_identity)
    except Exception:
        # Cache-key derivation is advisory only; never let an odd session object break calibration.
        session_identity = None
    try:
        cache_key = (symbol, window_days, min_bars_per_session, session_identity)
        if cache_key in _REGIME_BASELINE_CACHE:
            return _REGIME_BASELINE_CACHE[cache_key]
        baseline = _compute_regime_baseline_stds(symbol, window_days, min_bars_per_session, keying_session)
        _REGIME_BASELINE_CACHE[cache_key] = baseline
        return baseline
    except Exception:
        return []


def _compute_regime_baseline_stds(symbol, window_days, min_bars_per_session, keying_session=None):
    """Uncached baseline computation — see _load_regime_baseline_stds. Never raises."""
    try:
        from src.data.loader import DataLoader
        import pandas as pd
        df = DataLoader().get_data(symbol)
        if df is None or getattr(df, "empty", True) or "Close" not in df.columns:
            print(f"WARN: execution_verify regime baseline unavailable for {symbol} "
                  f"(no data or missing Close column) — using absolute thresholds")
            return []
        idx = df.index
        try:
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
        except (TypeError, AttributeError):
            pass
        cutoff = idx.max() - timedelta(days=window_days)
        sub = df.loc[idx >= cutoff].copy()
        sub["_utc_date"] = idx[idx >= cutoff].date
        # #1095: baseline and scored bars must partition the same bar stream, or a wrap
        # session's percentile cutoffs come from a different partition than the labels they gate.
        wrap = keying_session is not None and keying_session.start_time > keying_session.end_time
        if wrap:
            from src.live.session import session_date as _session_date_key
            sub["_session_date"] = [
                _session_date_key(ts, keying_session)
                for ts in pd.DatetimeIndex(sub.index).to_pydatetime()
            ]
        else:
            sub["_session_date"] = sub["_utc_date"]
        baseline = []
        for _, group in sub.groupby("_session_date"):
            if len(group) < min_bars_per_session:
                continue
            std = session_return_std(group["Close"].to_numpy())
            if std is not None:
                baseline.append(std)
        return baseline
    except Exception as exc:
        print(f"WARN: execution_verify regime baseline load failed for {symbol}: {exc} "
              f"— using absolute thresholds")
        return []


def _params_from_seat(seat):
    params = _row_get(seat, "parameters")
    if params is None:
        return {}
    if isinstance(params, dict):
        return params
    try:
        import json
        return json.loads(params)
    except Exception:
        return {}


def _resolve_live_session(seat):
    """Resolve the seat's live trading-session window EXACTLY as the executor does (#590).

    The live executor gates every entry on `SessionConfig.can_enter()`
    (engine/src/live/executor.py: `if strategy.session and not strategy.session.can_enter(): continue`)
    — default RTH 09:30-16:00 ET, Mon-Fri, with no new entries in the last
    `no_new_entries_minutes`. The VectorizedBacktester counterfactual has NO session-OPEN
    gate (it only flattens at 16:59 ET), so it enters across the full overnight Globex
    session — trades the live RTH-gated seat structurally never takes. Those inflate
    `unmatched_bt` and depress coverage (issue #590: 13-65% of backtest entries on mature
    bench seats fall outside the live session; filtering to the live window ~doubles coverage).

    EXECUTOR-MIRROR INVARIANT (issue #593). The verifier's session MUST equal the executor's.
    The executor builds `strategy.session` via `get_session_config(session_start, session_end,
    trading_days)` with a NULL->RTH (09:30-16:00 ET) default (executor.py:1395-1397, 1771-1772)
    and NEVER reads `winners.best_session` — best_session is aspirational discovery metadata
    consumed only by `session_deploy_gate.py` for firm deploy-legality, NOT the live entry gate.
    #664 made this resolver prefer `session_name_to_config(best_session)`, which returns None
    (no filter, 24/5) for `best_session='GLOBEX'`. That DIVERGED from the executor: a
    GLOBEX-winner seat with NULL/RTH session columns is RTH-gated LIVE (confirmed 2026-07-03 —
    such seats open positions only 09:30-16:00 ET, zero overnight) while this resolver treated
    it as 24/5, so the overnight backtest counterfactual entries the live seat structurally
    never takes stayed in `unmatched_bt` and crushed coverage (issue #593 — the residual #590
    was built to remove, re-introduced for the GLOBEX cohort: GLOBEX seats coverage ~0.19-0.41
    vs RTH/ASIA seats ~0.75-1.00). Mirror the executor by resolving from the session COLUMNS,
    not best_session. `get_session_config` is wrap-aware for populated windows (ASIA
    19:00->04:00 keeps the overnight SessionConfig), so it covers every case the executor covers.

    Fail-safe: any import/resolve failure returns None so the caller SKIPS filtering and
    preserves the pre-#590 (no-filter) behavior — it never raises and never wrongly drops.
    """
    try:
        from src.live.session import get_session_config  # type: ignore
        # Executor-mirror: session_start/session_end/trading_days with NULL->RTH default,
        # exactly as executor.py constructs strategy.session. Do NOT consult best_session —
        # the executor doesn't, so neither can the fidelity check (issue #593).
        return get_session_config(
            _row_get(seat, "session_start"),
            _row_get(seat, "session_end"),
            _row_get(seat, "trading_days"),
        )
    except Exception as exc:
        # Surface the swallowed cause (matching this file's _load_session_closes WARN precedent)
        # so a systematic regression (bad import / changed signature) is not invisible. The
        # fail-safe (no filter) is preserved; main()'s fleet-wide no-op WARN is the aggregate signal.
        print(f"WARN: #590/#593 live-session resolve failed for seat {_row_get(seat, 'id')}: {exc} "
              f"— session filter SKIPPED (unmatched_bt reverts to pre-#590)")
        return None


def _entry_in_live_session(entry_time, session) -> bool:
    """True if a backtest EntryTime (naive-UTC, from _normalize_time_series) falls inside the
    seat's live session entry window. Mirrors the executor's `session.can_enter()` gate.

    Fail-safe: on any conversion error returns True (keep the entry) — the filter must never
    DROP a backtest signal it cannot classify, only ones it can confirm are off-session.
    """
    try:
        import pandas as pd  # type: ignore
        ts = pd.Timestamp(entry_time)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        et = ts.tz_convert(ET).to_pydatetime()
        return bool(session.can_enter(et))
    except Exception:
        return True


def compute_seat_verdict(seat, args, slippage_eta) -> dict:
    sid = _row_get(seat, "id")
    current_status = _row_get(seat, "execution_status")
    strategy_type_id = _row_get(seat, "strategy_type_id")
    instrument_id = _row_get(seat, "instrument_id")
    params = _params_from_seat(seat)
    # Resolved contract quantity is the size baseline (F1): the backtest counterfactual is
    # size-agnostic (unit 1), so comparing live size to a literal 1 false-quarantines every
    # contract_size != 1 seat. The seat's intended count is _expected_contract_qty.
    expected_qty = _expected_contract_qty(_row_get(seat, "contract_size"))
    window_start = _row_get(seat, "window_start")
    target_date = _row_get(seat, "target_date")
    # The default only preserves direct legacy/unit callers that do not carry the
    # post-#1390 column. A selected DB row always carries this field and NULL is unsafe.
    session_entry_model = _row_get(seat, "session_entry_model", "calendar_day")
    evidence_entry_model = _row_get(seat, "evidence_entry_model")
    if _entry_model_baseline_mismatch(session_entry_model, evidence_entry_model):
        print(
            "ALARM: entry_model_baseline_mismatch seat=%s session_entry_model=%s "
            "evidence_entry_model=%s — DEFERRING without scoring"
            % (sid, session_entry_model, evidence_entry_model)
        )
        return _defer_result_dict(
            seat,
            "defer: entry_model_baseline_mismatch session_entry_model=%s evidence_entry_model=%s"
            % (session_entry_model, evidence_entry_model),
        )

    try:
        from src.backtest.session_entry_model import entry_model_to_trading_day_entries
        trading_day_entries = entry_model_to_trading_day_entries(session_entry_model)
    except Exception as exc:
        return _defer_result_dict(
            seat, "defer: invalid session_entry_model %r: %s" % (session_entry_model, exc), True
        )

    try:
        # Ground truth FIRST (issue #503). A seat whose live_positions carry no matched
        # nt_executions yields zero live round-trips, yet the backtest still produces
        # trades — and treating those as unmatched-BT T0 fatal divergences (accumulate_window
        # -> decide_execution_verdict t0>0) wrongly QUARANTINES a fill-matching coverage gap.
        # The scorer's contract (module docstring) is that insufficient ground truth DEFERS
        # ('verifying'), never fails. Short-circuit before the expensive backtest so:
        #   (a) a no-ground-truth seat can never mint phantom T0s from unmatched BT trades, and
        #   (b) a benign sparse-cohort defer never runs a backtest that could trip the
        #       systemic error-defer alarm (is_error_defer defaults False here).
        # Seats that DO have matched fills proceed normally and still quarantine on real
        # per-trade T0 divergences ("a T0 never rides through").
        #
        # #690 / #704 step 2: the old `any(uncomputable) -> defer` here was WRONG — it deferred a
        # whole seat on a handful of transient single-leg round-trips (a late-session trade whose
        # opposite leg links on the NEXT nightly run) even with 40+ computable ones, stranding 35
        # bench seats. The handling now lives DOWNSTREAM, not as a pre-pairing filter (which would
        # erase the overtrading signal — see below): uncomputable round-trips are KEPT in `live` so
        # they still flow into _map_bt_to_live. An uncomputable round-trip with NO backtest
        # counterpart correctly counts toward unmatched_live (the #507 overtrading guard); one that
        # DOES time-pair a backtest signal is a legit-but-unverifiable trade and is excluded from
        # tier-scoring (matched_unscorable) by accumulate_window — NOT error-deferred. A seat whose
        # PAIRED trades are MOSTLY unscorable still DEFERS via the unscorable-rate gate in
        # decide_execution_verdict. The `if not live` no-ground-truth defer (#503) is preserved.
        live = _row_get(seat, "live_roundtrips") or []
        if not live:
            return _defer_result_dict(
                seat,
                "defer: no matched nt_executions ground-truth fills in window — "
                "fill-matching coverage gap, not an execution divergence",
            )

        # #1089: the session must be resolved BEFORE the backtest so the counterfactual can be
        # entry-gated to the live seat's window. #590 filtered off-session BT ENTRIES out of the
        # coverage gap after the fact, which removed their count but not their OCCUPANCY: the
        # simulator still opened overnight positions and held them into RTH, so it could not take
        # the in-session entry the (flat) live seat did take, and that live trade was booked as
        # unmatched_live "possible overtrading". On the three blocked MNQ donchian seats 66-81% of
        # unmatched-live trades landed while the counterfactual was already in a position. Gating
        # entries pre-simulation makes the counterfactual's book mirror the live seat's.
        # (Resolution below is unchanged; only its POSITION in the function moved.)
        keying_session = _resolve_live_session(seat)
        session = None if getattr(args, "no_session_filter", False) else keying_session

        ev = _import_edge_validate()
        # No boundary grace (#2180): #590 kept pre-open signals on the backtest side because the
        # live seat used to catch them up on its first in-session tick. Live now refuses any
        # signal whose entry bar fails can_enter (executor._signal_entry_in_session), so a grace
        # here would only manufacture unmatched_bt entries at the open. Keep this equal to the
        # selection backtest's (0) so the counterfactual mirrors live.
        bt = ev.run_full_backtest(
            strategy_type_id, instrument_id, params, slippage_eta,
            entry_session=session,
            entry_session_grace_secs=0,
            trading_day_entries=trading_day_entries,
        )
        if bt is None or bt.get("error"):
            return _defer_result_dict(seat, f"defer: backtest error: {bt.get('error') if bt else 'unknown'}", True)

        trades_df = bt.get("trades_df")
        if trades_df is None:
            return _defer_result_dict(seat, "defer: backtest returned no trades_df")

        import pandas as pd
        df = trades_df.copy()
        df["EntryTime_norm"] = _normalize_time_series(df["EntryTime"])
        df = df[df["EntryTime_norm"].dt.date >= window_start]

        # #566: expected directional live-vs-BT entry lag = the strategy's ENTRY bar period.
        # The backtest stamps entry at the next bar's OPEN (`vectorized.py` entry_idx=i+1); the
        # live fill is wall-clock NOW() ~1 entry-bar later (bar completes → executor evaluates →
        # order round-trips), so the gap scales with the entry timeframe (~5min for 5m, ~0.5min
        # for 1m). Centering the match window + timing tier on this lag lets the SAME trade pair
        # (matched_trades>0) and stay T1 instead of stranding coarse-bar seats at 0 matched (#566).
        expected_lag_secs = _expected_entry_lag_secs(strategy_type_id, params)
        # #1339: keep expected_lag_secs for pairing/tier timing; only the price-move credit uses
        # this measured physical envelope.
        physical_lag_secs = _physical_entry_lag_secs(expected_lag_secs)

        # #1248 (M1): the configured bracket offsets that define this seat's TP and SL legs.
        _bracket_sl_ticks, _bracket_tp_ticks = _bracket_ticks_from_params(params)

        # #1359 dead-gate guard: a future signal-close backtest must not be silently scored
        # with this next-bar-open model. Re-derive the entry model before changing this seam.
        if _backtest_entry_semantic(strategy_type_id, params) != BT_ENTRY_NEXT_BAR_OPEN:
            raise RuntimeError(
                "#1359: vectorized backtest entry semantic changed; scorer must not silently "
                "score a signal-close backtest with a next-bar-open model. Re-derive entry scoring."
            )
        evidence_based = not getattr(args, "no_evidence_based_fill_model", False)

        cfg = ev._get_instrument_config(instrument_id, slippage_eta)
        if not cfg or not _is_finite_number(cfg.get("tick_size")):
            return _defer_result_dict(seat, "defer: missing instrument tick_size", True)
        tick_size = float(cfg["tick_size"])

        # #637 (Gate E ASIA reconcile): the #599 foundation asked to EXCLUDE ASIA (start>end
        # wrap) from execution_verify until its cross-midnight keying was fixed. #629 fixed the
        # keying directly (the session-aware `session_date` re-keying below + the wrap-aware bar
        # keying in `_load_session_closes`), so an ASIA seat's BT and live legs now pair here with
        # ZERO key-space drift — there is NO ASIA exclusion to lift (none was ever re-added after
        # #629). The remaining ASIA concern is the FLATTEN side (a held overnight position crossing
        # the wrap), but execution_verify is a backtest-vs-live FIDELITY SCORER: it never holds or
        # flattens a position, so it has no flatten side to gate. Overnight FLATTEN/gap safety is
        # enforced separately by the deploy gate (Gate A legality + Gate E gap kill-test,
        # engine/src/core/session_deploy_gate.py) and stays gated to the P3 funded cutover (#600)
        # by the hard invariant. So ASIA is FULLY HANDLED in this scorer; nothing here is deferred.
        #
        # #629: resolve the seat's live session ONCE. It drives BOTH the session_date keying
        # (always — independent of --no-session-filter) and the #590 off-session exclusion below.
        # #1089 moved the `keying_session` / `session` resolution ABOVE the run_full_backtest call
        # so the counterfactual can be entry-gated; it is deliberately not re-resolved here.
        # #629: ASIA-wrap parity — key live AND backtest legs (and the regime bars below) by the
        # session-START trading date via the ONE shared helper so a cross-midnight session's legs
        # land in the SAME _map_bt_to_live bucket and pair. Byte-identical to the prior naive .date()
        # keying for NON-WRAP sessions / a None (resolve-failure) session.
        # #593: _resolve_live_session now mirrors the executor (get_session_config from the
        # session COLUMNS, not best_session), so a cross-midnight ASIA seat's wrap is detected
        # from populated session_start/session_end (19:00/04:00) — the same values the executor
        # reads. A seat whose session columns are NULL keys/gates as RTH in BOTH the executor
        # and here (executor parity), regardless of best_session.
        # session.py is pure stdlib; lazy import mirrors _resolve_live_session and keeps load depless.
        from src.live.session import session_date as _session_date_key

        live_by_day = {}
        for trade in live:
            sd = _session_date_key(trade.get("opened_at"), keying_session)
            if sd is None:
                # opened_at is NOT NULL in prod (lp.opened_at); a None here is only synthetic.
                # Fall back to the load-time stored key rather than bucketing under None (which
                # would also poison the sorted(session_dates) merge below with a TypeError).
                sd = trade.get("session_date")
            # Re-key in place so every downstream consumer (accumulate_window span_start /
            # sessions_seen, regime-close lookups) uses the same session-aware key.
            trade["session_date"] = sd
            live_by_day.setdefault(sd, []).append(trade)

        # #590: the VectorizedBacktester has no session-OPEN gate; the live executor gates every
        # entry on session.can_enter() (default RTH 09:30-16:00 ET). Off-session backtest signals
        # (overnight Globex / pre-open / after-close / off-days) the live seat never executes
        # inflate unmatched_bt — an apples-to-oranges coverage gap, not an execution divergence.
        # We do NOT pre-filter the entries before pairing: a signal forming just before the open
        # (e.g. 09:28) and executed by the live seat just after 09:30 is a LEGITIMATE pair within
        # the timing tolerance, and dropping its off-session BT side pre-pairing would orphan the
        # live trade into unmatched_live (unscored) and MASK an open-boundary divergence (Forge
        # HIGH). Instead: pair on ALL entries (boundary pairs stay tier-classified), then exclude
        # only the OFF-SESSION *unmatched* entries from the coverage gap below. Default ON;
        # `--no-session-filter` reverts. session=None (resolve failure) -> pre-#590 no-filter path.
        session = None if getattr(args, "no_session_filter", False) else keying_session
        out_of_session = 0

        bt_by_day = {}
        bt_rows_by_day = {}
        for _, row in df.iterrows():
            entry_time = row.get("EntryTime_norm")
            # #629: same shared session-START keying as the live side (byte-identical for non-wrap).
            session_date = _session_date_key(entry_time, keying_session)
            if session_date is None:
                return _defer_result_dict(seat, "defer: backtest EntryTime could not be normalized", True)
            action = "Buy" if row.get("Direction") == "Long" else "Sell"
            entry = {
                "time": entry_time,
                "action": action,
            }
            bt_trade = {
                "action": action,
                "size": expected_qty,
                "entry_price": float(row.get("EntryPrice")) if _is_finite_number(row.get("EntryPrice")) else None,
                "exit_price": float(row.get("ExitPrice")) if _is_finite_number(row.get("ExitPrice")) else None,
                "entry_time_s": _epoch_seconds(entry_time),
            }
            bt_by_day.setdefault(session_date, []).append(entry)
            bt_rows_by_day.setdefault(session_date, []).append(bt_trade)

        pma = _import_post_market_audit()
        session_dates = sorted(set(bt_by_day.keys()) | set(live_by_day.keys()))
        # issue #507: load real 1m closes per session so classify_session_regime is truthful
        # (was hardcoded [] -> always low_vol -> regimes always 1). Fail-safe: {} on any failure.
        regime_closes_by_day = _load_session_closes(instrument_id, session_dates, keying_session)
        regime_baseline = _load_regime_baseline_stds(instrument_id, keying_session=keying_session)
        sessions = []
        for session_date in session_dates:
            bt_entries_day = bt_by_day.get(session_date, [])
            bt_trades_day = bt_rows_by_day.get(session_date, [])
            live_trades_day = live_by_day.get(session_date, [])
            mapped_bt, mapped_live, unmapped_bt, unmapped_live = pma._map_bt_to_live(
                bt_entries_day,
                live_trades_day,
                args.timing_tol_secs,
                expected_lag_secs=expected_lag_secs,
            )

            # Pair off the mutual-nearest mapping, consuming each live index once (F2).
            pairs = _build_session_pairs(
                bt_entries_day, bt_trades_day, live_trades_day, mapped_bt, mapped_live
            )

            # #590: exclude OFF-SESSION *unmatched* BT entries from the coverage gap. A matched
            # (paired) off-session boundary entry stays in `pairs` -> tier-classified (no masking);
            # only a backtest signal the live seat NEVER executed AND that falls outside the live
            # session window is dropped from unmatched_bt. session=None -> count all (pre-#590).
            if session is not None:
                in_session_unmapped = [
                    i for i in unmapped_bt
                    if _entry_in_live_session(bt_entries_day[i]["time"], session)
                ]
                unmatched_bt_count = len(in_session_unmapped)
                out_of_session += (len(unmapped_bt) - len(in_session_unmapped))
            else:
                unmatched_bt_count = len(unmapped_bt)

            sessions.append({
                "session_date": session_date,
                "bt_entries": bt_entries_day,
                "live_trades_full": live_trades_day,
                # Real bars (#507); empty list -> degenerate low_vol (fail-safe, never crashes).
                "session_bars": regime_closes_by_day.get(session_date, []),
                "regime_baseline": regime_baseline,
                "pairs": pairs,
                "unmatched_bt": unmatched_bt_count,
                "unmatched_live": len(unmapped_live),
            })

        # issue #507 (F2 fail-safe): a TOTAL regime-bar blackout (DataLoader failure / empty frame /
        # missing Close / session-date misalignment) would otherwise degrade every scored session to
        # a single degenerate low_vol bucket. Even with min_regimes restored to 2 (#835) this
        # remains a hazard — a blackout collapses regime DIVERSITY to a fake 1, so a stricter floor
        # would DEFER rather than silently pass, but a blackout is a DATA-INTEGRITY failure, not a
        # true single-regime window, and must be surfaced loudly regardless of the floor value.
        # If sessions with matched pairs exist but NONE has >=2 real closes, that is a data-
        # integrity failure, not a verdict -> DEFER loudly (is_error_defer). A partial blackout
        # (>=1 scored session has real bars) proceeds normally.
        scored_sessions = [s for s in sessions if s.get("pairs")]
        if scored_sessions and not any(len(s.get("session_bars") or []) >= 2 for s in scored_sessions):
            return _defer_result_dict(
                seat,
                "defer: regime bars unavailable for all scored sessions — data integrity, "
                "not a fidelity verdict",
                True,
            )

        roll_intersected = bool(pma.detect_contract_roll_days(target_date, [instrument_id]))
        acc = accumulate_window(
            sessions,
            args.band_ticks,
            tick_size,
            args.timing_tol_secs,
            roll_intersected,
            min_matched=args.min_matched,
            cross_seat=bool(getattr(args, "cross_seat_fills", False)),
            expected_lag_secs=expected_lag_secs,
            physical_lag_secs=physical_lag_secs,
            # #1323 step 2: same physical envelope, applied to the tier TIMING judgment.
            physical_timing_envelope=not bool(getattr(args, "legacy_timing_envelope", False)),
            evidence_based=evidence_based,
            # #1245: per-pair observability, off unless --dump-pairs is passed.
            dump_pairs=bool(getattr(args, "dump_pairs", False)),
            seat_id=sid,
            # #1248 (M1): bracket geometry from the winner's own `parameters` (present on
            # 25,263 rows). Missing/half-configured -> (None, None) -> the classifier is a
            # no-op for every pair on this seat and the skipped pairs are COUNTED, never
            # silently read as "not a flip and therefore fine".
            sl_ticks=_bracket_sl_ticks,
            tp_ticks=_bracket_tp_ticks,
            bracket_flip_exclusion=bool(getattr(args, "bracket_flip_exclusion", False)),
            bracket_divergence_exclusion=bool(
                getattr(args, "bracket_divergence_exclusion", False)),
            per_direction_basis=bool(getattr(args, "per_direction_basis", False)),
            per_direction_basis_min_pairs=int(getattr(
                args, "per_direction_basis_min_pairs",
                DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS)),
            bracket_flip_tol_ticks=float(getattr(
                args, "bracket_flip_tol_ticks", DEFAULT_BRACKET_FLIP_TOL_TICKS)),
        )
        if acc.get("error_defer"):
            return _defer_result_dict(seat, "defer: uncomputable matched trade tier", True)

        status, reason = decide_execution_verdict(
            acc["t0"], acc["t1"], acc["t2"], acc["matched"], acc["regimes"],
            acc["sessions"], acc["roll_intersected"], acc["pnl_gap"],
            args.min_matched, args.t1_rate, args.min_regimes, args.min_sessions,
            acc["coverage"], args.coverage_min,
            acc["unmatched_live"], args.unmatched_live_rate_max,
            getattr(args, "match_staleness_days", None),
            acc.get("matched_unscorable", 0),
            getattr(args, "uncomputable_rate_max", DEFAULT_UNCOMPUTABLE_RATE_MAX),
            # #736: production path supplies realized P&L so the gate runs on economics, not the
            # demoted t1_rate. None acc values (no scored pairs) revert to the legacy t1_rate path.
            live_pnl=acc.get("live_pnl"), bt_pnl=acc.get("bt_pnl"),
            fidelity_fraction=getattr(args, "fidelity_fraction", DEFAULT_FIDELITY_FRACTION),
            min_live_pnl=getattr(args, "min_live_pnl", DEFAULT_MIN_LIVE_PNL),
            # #835 (H9): P&L-orthogonal fill-fidelity gate. None medians (no scored pairs) skip it.
            median_entry_fill_delta_ticks=acc.get("median_entry_fill_delta_ticks"),
            median_exit_fill_delta_ticks=acc.get("median_exit_fill_delta_ticks"),
            max_fill_delta_ticks=getattr(args, "max_fill_delta_ticks", DEFAULT_MAX_FILL_DELTA_TICKS),
            # #1174 (§3c): p95 tail guard. None p95 (no scored samples) skips it in the verdict fn.
            entry_fill_delta_p95_ticks=acc.get("entry_fill_delta_p95_ticks"),
            exit_fill_delta_p95_ticks=acc.get("exit_fill_delta_p95_ticks"),
            fill_delta_tail_mult=getattr(args, "fill_delta_tail_mult", DEFAULT_FILL_DELTA_TAIL_MULT),
            # #1523 (decision 2): centre-relative tail. Always supplied (so the reason string can
            # report it); only the flag decides whether the gate reads it instead of the
            # zero-anchored p95 above.
            entry_fill_delta_p95_centered_ticks=acc.get("entry_fill_delta_p95_centered_ticks"),
            exit_fill_delta_p95_centered_ticks=acc.get("exit_fill_delta_p95_centered_ticks"),
            fill_delta_tail_centered=bool(getattr(
                args, "fill_delta_tail_centered", DEFAULT_FILL_DELTA_TAIL_CENTERED)),
            # #1166: raw medians for the auditable "(raw X)" rendering in breach reasons.
            median_entry_fill_delta_ticks_raw=acc.get("median_entry_fill_delta_ticks_raw"),
            median_exit_fill_delta_ticks_raw=acc.get("median_exit_fill_delta_ticks_raw"),
            # #1178: min-matched floor on the #9b tail guard (small-N p95 outlier-sensitivity).
            fill_delta_tail_min_matched=getattr(
                args, "fill_delta_tail_min_matched", DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED),
            fill_delta_median_min_matched=getattr(
                args, "fill_delta_median_min_matched", DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED),
            median_exit_fill_delta_ticks_adj=acc.get("median_exit_fill_delta_ticks_adj"),
            exit_model_selected=acc.get("exit_model_selected"),
            exit_model_evidence=(acc.get("n_exit_bracket"), acc.get("n_exit_flatten"),
                                 acc.get("n_exit_unresolved")),
            # #1248 (M1): flip diagnostics into every reason string + the (default-inert)
            # flip-direction asymmetry gate.
            bracket_flip_count=acc.get("bracket_flip_count", 0),
            bracket_flip_rate=acc.get("bracket_flip_rate"),
            bracket_flip_bt_tp_live_sl=acc.get("bracket_flip_bt_tp_live_sl", 0),
            bracket_flip_bt_sl_live_tp=acc.get("bracket_flip_bt_sl_live_tp", 0),
            bracket_flip_direction_skew=acc.get("bracket_flip_direction_skew"),
            bracket_flip_unclassifiable_pairs=acc.get("bracket_flip_unclassifiable_pairs", 0),
            bracket_flip_excluded=acc.get("bracket_flip_excluded", False),
            bracket_flip_asymmetry_max=getattr(
                args, "bracket_flip_asymmetry_max", DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX),
            bracket_flip_asymmetry_min_flips=getattr(
                args, "bracket_flip_asymmetry_min_flips",
                DEFAULT_BRACKET_FLIP_ASYMMETRY_MIN_FLIPS),
            # #1523: wider bracket-outcome divergence diagnostics (report-only).
            bracket_divergent_count=acc.get("bracket_divergent_count", 0),
            bracket_divergent_rate=acc.get("bracket_divergent_rate"),
            bracket_divergent_live_leg_only=acc.get("bracket_divergent_live_leg_only", 0),
            bracket_divergence_excluded=acc.get("bracket_divergence_excluded", False),
        )
        return {
            "id": sid,
            "current_status": current_status,
            "source_identity": _anchor_identity(seat),
            "status": status,
            "reason": reason,
            # Provenance is stamped only after this exact model ran successfully.
            "evidence_entry_model": session_entry_model,
            "t0": acc["t0"],
            "t1": acc["t1"],
            "t2": acc["t2"],
            "matched": acc["matched"],
            "unmatched_bt": acc["unmatched_bt"],
            "unmatched_live": acc["unmatched_live"],
            # #690 diagnostic: paired-but-uncomputable (single-leg) round-trips in the scored
            # window. Emitted even when the unscorable-rate gate does NOT fire, so a seat creeping
            # just UNDER --uncomputable-rate-max is watchable (the #590/#533 creeping-degradation /
            # dead-gate class) instead of only surfacing in the defer reason once it trips the cap.
            "matched_unscorable": acc.get("matched_unscorable", 0),
            "coverage": acc["coverage"],
            "regimes": acc["regimes"],
            # #1517: MUST travel with `regimes`. compute_seat_verdict rebuilds the result dict
            # key-by-key rather than splatting `acc`, so omitting this here silently makes the
            # whole label pipeline a no-op — persist_seat_result would read None and write NULL
            # on every run while regime_buckets_covered kept updating. The paired assertion is
            # test_compute_seat_verdict_carries_regime_labels_out_of_the_accumulator.
            "regime_labels": acc.get("regime_labels"),
            "pnl_gap": acc["pnl_gap"],
            # #736 diagnostics (not persisted — no columns): per-contract realized live/BT net
            # P&L over the scored set. Surfaced so the dry-run verdict distribution shows WHY a
            # seat passed/failed the realized-P&L gate (and so the fraction is auditable).
            "live_pnl": acc.get("live_pnl"),
            "bt_pnl": acc.get("bt_pnl"),
            # #835 diagnostics (not persisted — no columns): median SIGNED adverse fill delta
            # (ticks) per leg over the scored set. Surfaced so the dry-run verdict distribution
            # shows WHY a seat passed/failed the P&L-orthogonal fidelity gate (and so a seat
            # creeping toward the band is watchable before it trips — the #533 dead-gate class).
            "median_entry_fill_delta_ticks": acc.get("median_entry_fill_delta_ticks"),
            "median_exit_fill_delta_ticks": acc.get("median_exit_fill_delta_ticks"),
            # #1166: raw siblings (pre lag/anchor adjustment) — audit trail for the adjusted gate.
            "median_entry_fill_delta_ticks_raw": acc.get("median_entry_fill_delta_ticks_raw"),
            "median_exit_fill_delta_ticks_raw": acc.get("median_exit_fill_delta_ticks_raw"),
            # #1174 (§3c) diagnostics (not persisted): p95 |per-leg fill delta| — the tail-guard
            # input, surfaced so a seat creeping toward the tail threshold is watchable in dry-runs.
            "entry_fill_delta_p95_ticks": acc.get("entry_fill_delta_p95_ticks"),
            "exit_fill_delta_p95_ticks": acc.get("exit_fill_delta_p95_ticks"),
            # #1523 (decision 2): the centre-relative sibling, projection 1.
            "entry_fill_delta_p95_centered_ticks": acc.get("entry_fill_delta_p95_centered_ticks"),
            "exit_fill_delta_p95_centered_ticks": acc.get("exit_fill_delta_p95_centered_ticks"),
            "fill_delta_tail_centered": bool(getattr(
                args, "fill_delta_tail_centered", DEFAULT_FILL_DELTA_TAIL_CENTERED)),
            # #1393: this floor is diagnostic-only like #1178's tail floor (no DB column).
            # Its active state lets a deferred median breach be audited after the run.
            "fill_delta_median_min_matched": getattr(
                args, "fill_delta_median_min_matched", DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED),
            "median_gate_active": bool(
                acc["matched"] >= int(getattr(
                    args, "fill_delta_median_min_matched", DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED))),
            "median_exit_fill_delta_ticks_adj": acc.get("median_exit_fill_delta_ticks_adj"),
            "entry_fill_delta_p95_ticks_raw": acc.get("entry_fill_delta_p95_ticks_raw"),
            "exit_fill_delta_p95_ticks_raw": acc.get("exit_fill_delta_p95_ticks_raw"),
            "exit_fill_delta_p95_ticks_adj": acc.get("exit_fill_delta_p95_ticks_adj"),
            "n_exit_adj_selected": acc.get("n_exit_adj_selected"),
            "n_scored_pairs": acc.get("n_scored_pairs"),
            # #1339 diagnostics: kept in the per-seat result so historical re-scores can
            # compare the legacy and measured credit models without losing late executions.
            "late_entry_pairs": acc.get("late_entry_pairs"),
            "late_entry_rate": acc.get("late_entry_rate"),
            "median_entry_lateness_secs": acc.get("median_entry_lateness_secs"),
            "p95_entry_lateness_secs": acc.get("p95_entry_lateness_secs"),
            "physical_lag_secs": acc.get("physical_lag_secs"),
            # #1323 step 2: the tier-timing envelope actually used, and the demotion count it
            # produced — so a status change can be attributed to this split, not guessed at.
            "tier_timing_lag_secs": acc.get("tier_timing_lag_secs"),
            "physical_timing_envelope": acc.get("physical_timing_envelope"),
            "timing_demoted_pairs": acc.get("timing_demoted_pairs"),
            "exit_model_selected": acc.get("exit_model_selected"),
            "n_exit_bracket": acc.get("n_exit_bracket"),
            "n_exit_flatten": acc.get("n_exit_flatten"),
            "n_exit_unresolved": acc.get("n_exit_unresolved"),
            # #1248 (M1) diagnostics (not persisted — no columns): bracket-outcome flip counts,
            # rate, direction split, skew, unclassifiable count and whether the exclusion path
            # was active. Projection 1 of 2 — see BRACKET_FLIP_RESULT_KEYS.
            **{_k: acc.get(_k) for _k in BRACKET_FLIP_RESULT_KEYS},
            # #590 diagnostics (not persisted): off-session unmatched entries excluded from the
            # coverage gap, and whether the live-session filter actually resolved for this seat.
            # main() aggregates these to WARN on a fleet-wide silent no-op (the #533 dead-gate
            # class: if session resolution regresses, the filter quietly reverts to pre-#590 and
            # the run still reports a healthy ✅).
            "off_session_bt_dropped": out_of_session,
            "session_filter_resolved": (session is not None),
            "is_error_defer": False,
        }
    except Exception as exc:
        return _defer_result_dict(seat, f"defer: DB/orchestration error: {exc}", True)


def _load_roundtrips_for_seat(db, sid, winner_id, reset_at, window_start_base, args, seat=None):
    """#666: resolve (window_start, live_roundtrips) for a seat, honouring --cross-seat-fills.

    Cross-seat ON: window_start is the UN-floored staleness base (so the backtest counterfactual,
    filtered at window_start, spans the full sibling fill history); the per-sibling
    execution_evidence_reset_at clause inside the loader does ALL the flooring, including this
    seat's own epoch. The current seat's session columns are passed so the union only pulls
    session-identical siblings (Forge CRITICAL #2). Cross-seat OFF: window_start is floored at
    THIS seat's epoch and the loader scopes to this live_strategy_id only — byte-identical to the
    historical single-seat path.
    """
    # Align the window decision with the loader's branch condition: _load_live_roundtrips only
    # takes the cross-seat branch when `cross_seat AND winner_id is not None`. Gating the
    # un-flooring on the SAME condition means a NULL-winner_id seat (winner_id is NOT NULL in
    # schema, so defensive) keeps the single-seat reset-epoch floor instead of silently running
    # un-floored down the single-seat else branch — which would skip #530 flooring (in-house MED).
    cross_seat = bool(getattr(args, "cross_seat_fills", False)) and winner_id is not None
    if cross_seat:
        window_start = window_start_base
        reset_after = None
    else:
        window_start = _effective_window_start(window_start_base, reset_at)
        reset_after = reset_at if bool(getattr(args, "historical_rescore", False)) else None
    roundtrips = _load_live_roundtrips(
        db, sid, window_start, winner_id=winner_id, cross_seat=cross_seat,
        session_start=_row_get(seat, "session_start") if seat is not None else None,
        session_end=_row_get(seat, "session_end") if seat is not None else None,
        trading_days=_row_get(seat, "trading_days") if seat is not None else None,
        exclude_pre_session_test=bool(getattr(args, "historical_rescore", False)),
        reset_after=reset_after,
    )
    return window_start, roundtrips


def verify_seat(db, seat, args, slippage_eta) -> dict:
    target_date = date.today()
    session_entry_model = _row_get(seat, "session_entry_model", "calendar_day")
    evidence_entry_model = _row_get(seat, "evidence_entry_model")
    if _entry_model_baseline_mismatch(session_entry_model, evidence_entry_model):
        sid = _row_get(seat, "id")
        print(
            "ALARM: entry_model_baseline_mismatch seat=%s session_entry_model=%s "
            "evidence_entry_model=%s — DEFERRING without scoring"
            % (sid, session_entry_model, evidence_entry_model)
        )
        return _defer_result(
            db, seat, args,
            "defer: entry_model_baseline_mismatch session_entry_model=%s evidence_entry_model=%s"
            % (session_entry_model, evidence_entry_model),
        )
    match_staleness_days = getattr(args, "match_staleness_days", args.window_days)
    window_start_base = target_date - timedelta(days=match_staleness_days)
    window_start, roundtrips = _load_roundtrips_for_seat(
        db, _row_get(seat, "id"), _row_get(seat, "winner_id"),
        _row_get(seat, "execution_evidence_reset_at"), window_start_base, args, seat=seat,
    )
    seat_dict = {
        "id": _row_get(seat, "id"),
        "execution_status": _row_get(seat, "execution_status"),
        "winner_id": _row_get(seat, "winner_id"),
        "sim_account_id": _row_get(seat, "sim_account_id"),
        "contract_size": _row_get(seat, "contract_size"),
        "role": _row_get(seat, "role"),
        "is_enabled": _row_get(seat, "is_enabled"),
        "account_category": _row_get(seat, "account_category"),
        "account_name": _row_get(seat, "account_name"),
        "base_timeframe": _row_get(seat, "base_timeframe"),
        "stored_t0": _row_get(seat, "stored_t0"),
        "stored_t1": _row_get(seat, "stored_t1"),
        "stored_t2": _row_get(seat, "stored_t2"),
        "stored_matched": _row_get(seat, "stored_matched"),
        "stored_regimes": _row_get(seat, "stored_regimes"),
        "stored_pnl_gap": _row_get(seat, "stored_pnl_gap"),
        "has_forward_bench_row": _row_get(seat, "has_forward_bench_row"),
        "execution_evidence_reset_at": _row_get(seat, "execution_evidence_reset_at"),
        "session_entry_model": _row_get(seat, "session_entry_model", "calendar_day"),
        "entry_timing_mode": _row_get(seat, "entry_timing_mode"),
        "evidence_entry_model": _row_get(seat, "evidence_entry_model"),
        "strategy_type_id": _row_get(seat, "strategy_type_id"),
        "instrument_id": _row_get(seat, "instrument_id"),
        "parameters": _row_get(seat, "parameters"),
        # #590: live session window (None-safe — get_session_config defaults to RTH).
        "session_start": _row_get(seat, "session_start"),
        "session_end": _row_get(seat, "session_end"),
        "trading_days": _row_get(seat, "trading_days"),
        "live_roundtrips": roundtrips,
        "window_start": window_start,
        "target_date": target_date,
    }
    result = compute_seat_verdict(seat_dict, args, slippage_eta)
    persist_seat_result(db, result, args)
    return result


def _load_seats(db, args):
    from sqlalchemy import text

    if args.strategy_id is not None:
        return db.execute(
            text(
                "SELECT ls.id, ls.execution_status, ls.winner_id, ls.sim_account_id, ls.contract_size, "
                "ls.execution_evidence_reset_at, ls.entry_timing_mode, "
                "ls.session_entry_model, ls.evidence_entry_model, "
                "ls.session_start, ls.session_end, ls.trading_days, "
                "w.strategy_type_id, w.instrument_id, w.parameters, "
                "w.best_session "
                "FROM live_strategies ls "
                "JOIN winners w ON ls.winner_id = w.id "
                "WHERE ls.id = :sid"
            ),
            {"sid": args.strategy_id},
        ).fetchall()

    limit_clause = " LIMIT :limit" if args.limit is not None else ""
    params = {"limit": args.limit} if args.limit is not None else {}

    # #725 AC-7: L3 post-promotion fidelity monitor cohort. The default cohort below is
    # role='bench' (promotion candidates). --live-monitor instead scores the LIVE fleet
    # (role='live' AND is_enabled) so the SAME T0/T1/P&L engine attests post-promotion
    # fidelity. We include grandfathered live seats (no execution_status filter) — they
    # are real money and must be monitored; the demote decision is driven by the verdict,
    # not the prior status.
    if getattr(args, "live_monitor", False):
        return db.execute(
            text(
                "SELECT ls.id, ls.execution_status, ls.winner_id, ls.sim_account_id, ls.contract_size, "
                "ls.execution_evidence_reset_at, ls.entry_timing_mode, "
                "ls.session_entry_model, ls.evidence_entry_model, "
                "ls.session_start, ls.session_end, ls.trading_days, "
                "w.strategy_type_id, w.instrument_id, w.parameters, "
                "w.best_session "
                "FROM live_strategies ls "
                "JOIN winners w ON ls.winner_id = w.id "
                "WHERE ls.role = 'live' "
                "AND ls.is_enabled = true "
                "ORDER BY ls.id" + limit_clause
            ),
            params,
        ).fetchall()

    status_filter = "('pending','verifying','exec_failed')" if getattr(args, "include_failed", False) else "('pending','verifying')"
    # Seat verification is not the end of archetype evidence collection. In
    # particular, a verified one-regime seat must keep reporting measured labels
    # so the pool can reach its two-regime gate. Inherited descendants remain
    # outside this independent-anchor cohort to prevent circular certification.
    cohort_filter = (
        f"(ls.execution_status IN {status_filter} OR "
        "(ls.execution_status='execution_verified' AND "
        "COALESCE(ls.inherited_status,'') <> 'inherited_from_archetype'))"
    )

    # Cohort = promotion candidates only: live_strategies.role = 'bench'. This mirrors
    # the promotion gate (refresh_bench.ts promoteVerifiedBenchRows promotes ONLY
    # role='bench' rows) so P2 verifies exactly the seats P3 can promote — verify what
    # gets promoted, nothing else. Excludes role='live' (grandfathered production seats,
    # also redundantly skipped via execution_status) and role='test'. exec_failed can be
    # re-verified via --include-failed because it is triage/actionable, not terminal;
    # quarantined and grandfathered remain outside the default bench cohort. The prior
    # COALESCE(sa.account_type, ...) clause referenced a sim_accounts column that does
    # not exist on the prod schema (the real discriminator is the role column) and
    # crashed every default run; the sim_accounts JOIN existed only for that filter and
    # is dropped. See issue #501.
    #
    # is_enabled = true: a disabled bench seat is not a promotion candidate, so it needs
    # no execution verdict. The dora cohort is 158 pending/verifying bench seats but only
    # ~48 are enabled, so scoring the ~110 disabled ones ~3x'd the runtime (49 min vs a
    # projected ~15) and ate into the wrapper's 3600s cap. This scopes P2 to the same
    # enabled cohort the funnel (ft_funnel.py) reports. See issue #513.
    return db.execute(
        text(
            "SELECT ls.id, ls.execution_status, ls.winner_id, ls.sim_account_id, ls.contract_size, "
                "ls.execution_evidence_reset_at, ls.entry_timing_mode, "
                "ls.session_entry_model, ls.evidence_entry_model, "
                "ls.session_start, ls.session_end, ls.trading_days, "
            "w.strategy_type_id, w.instrument_id, w.parameters, "
            "w.best_session "
            "FROM live_strategies ls "
            "JOIN winners w ON ls.winner_id = w.id "
            f"WHERE {cohort_filter} "
            "AND ls.execution_status != 'grandfathered' "
            "AND ls.role = 'bench' "
            "AND ls.is_enabled = true "
            "ORDER BY ls.id" + limit_clause
        ),
        params,
    ).fetchall()


def _load_historical_seats(db, args):
    """Load read-only historical re-score seats with usable real fill evidence.

    Historical reporting is deliberately broader than the daily promotion scorer:
    enabled and disabled bench/live rows are included when they have joined
    live_positions/nt_executions evidence in the staleness window. role='test' and
    pre-session connectivity-test fills are excluded so synthetic plumbing checks do
    not become strategy-signal evidence.
    """
    from sqlalchemy import text

    limit_clause = " LIMIT :limit" if args.limit is not None else ""
    target_date = date.today()
    window_start_base = target_date - timedelta(days=args.match_staleness_days)
    params = {"start": window_start_base}
    if args.limit is not None:
        params["limit"] = args.limit

    return db.execute(
        text(
            "SELECT ls.id, ls.execution_status, ls.winner_id, ls.sim_account_id, ls.contract_size, "
            "ls.execution_evidence_reset_at, ls.entry_timing_mode, "
            "ls.session_entry_model, ls.evidence_entry_model, "
            "ls.session_start, ls.session_end, ls.trading_days, "
            "ls.role, ls.is_enabled, "
            "ls.t0_count AS stored_t0, ls.t1_count AS stored_t1, "
            "ls.t2_count AS stored_t2, ls.matched_trades AS stored_matched, "
            "ls.regime_buckets_covered AS stored_regimes, ls.pnl_gap AS stored_pnl_gap, "
            "COALESCE(sa.role, ls.role, 'unknown') AS account_category, "
            "sa.name AS account_name, "
            "w.strategy_type_id, w.instrument_id, w.parameters, "
            "w.best_session, w.base_timeframe, "
            "EXISTS ("
            "  SELECT 1 FROM forward_test_bench ftb "
            "  WHERE ftb.winner_id = ls.winner_id "
            "    AND (ftb.sim_account_id = ls.sim_account_id OR ftb.sim_account_id IS NULL) "
            "    AND ftb.retired_at IS NULL"
            ") AS has_forward_bench_row "
            "FROM live_strategies ls "
            "JOIN winners w ON ls.winner_id = w.id "
            "LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id "
            "WHERE ls.role IN ('bench','live') "
            "AND COALESCE(ls.role, '') <> 'test' "
            "AND EXISTS ("
            "  SELECT 1 "
            "  FROM live_positions lp "
            "  JOIN nt_executions ne ON ne.matched_position_id = lp.id "
            "  WHERE lp.live_strategy_id = ls.id "
            "    AND lp.opened_at >= :start "
            "    AND (ls.execution_evidence_reset_at IS NULL "
            "         OR lp.opened_at >= ls.execution_evidence_reset_at) "
            "    AND COALESCE(ne.classification, '') <> 'pre_session_test'"
            ") "
            "ORDER BY ls.role, ls.id" + limit_clause
        ),
        params,
    ).fetchall()


def _historical_report_path(args):
    if getattr(args, "historical_report_jsonl", None):
        return args.historical_report_jsonl
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    return os.path.join(os.getcwd(), "reports", f"execution_verify_historical_{stamp}.jsonl")


def _safe_json_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    try:
        import decimal
        if isinstance(value, decimal.Decimal):
            return float(value)
    except Exception:
        pass
    return value


def _json_dump(record):
    def _default(value):
        converted = _safe_json_value(value)
        if converted is value:
            return str(value)
        return converted
    return json.dumps(record, sort_keys=True, default=_default)


def _base_timeframe_for_report(seat):
    base_tf = _row_get(seat, "base_timeframe")
    if base_tf:
        return base_tf
    return _params_from_seat(seat).get("base_timeframe")


def _deploy_relevance(seat):
    role = str(_row_get(seat, "role", "") or "").lower()
    enabled = bool(_row_get(seat, "is_enabled", False))
    if role == "bench":
        if enabled:
            return "enabled_bench_candidate"
        return "disabled_bench_historical_evidence"
    if role == "live":
        if enabled:
            return "enabled_live_evidence"
        return "disabled_live_historical_evidence"
    return "not_deploy_relevant"


def _derive_report_archetype_key(seat):
    params = _params_from_seat(seat)
    slippage_tier = params.get("slippage_tier")
    sl_ticks = params.get("sl_ticks")
    try:
        av = _import_archetype_verify()
        return av.derive_archetype_key(
            _row_get(seat, "instrument_id"),
            _row_get(seat, "contract_size"),
            _row_get(seat, "strategy_type_id"),
            slippage_tier,
            sl_ticks,
        )
    except Exception:
        inst = str(_row_get(seat, "instrument_id") or "UNKNOWN").split(".")[0].upper()
        try:
            scale = "micro" if float(_row_get(seat, "contract_size") or 1.0) < 1.0 else "standard"
        except Exception:
            scale = "standard"
        return f"{inst}|{scale}|type:{str(_row_get(seat, 'strategy_type_id') or 'unknown').lower()}|unknown"


def _stale_status_flags(current_status, recomputed_status):
    current = str(current_status or "")
    recomputed = str(recomputed_status or "")
    terminal_failures = {"exec_failed", "quarantined"}
    stale = (
        (current in {"exec_failed", "quarantined"} and recomputed != current)
        or (current == "execution_verified" and recomputed in terminal_failures)
    )
    retry = current in terminal_failures and recomputed not in terminal_failures
    return stale, retry


def _historical_candidate_sufficient(result):
    return (
        int(result.get("matched", 0) or 0) >= DEFAULT_MIN_MATCHED
        and int(result.get("t0", 0) or 0) == 0
        and int(result.get("regimes", 0) or 0) >= DEFAULT_MIN_REGIMES
    )


def _historical_row_record(seat, result):
    current_status = _row_get(seat, "execution_status")
    recomputed_status = result.get("status")
    stale, retry = _stale_status_flags(current_status, recomputed_status)
    archetype_key = _derive_report_archetype_key(seat)
    base_tf = _base_timeframe_for_report(seat)
    gap_key = f"{_row_get(seat, 'instrument_id')}|{_row_get(seat, 'strategy_type_id')}|{base_tf}"
    candidate_sufficient = _historical_candidate_sufficient(result)
    return {
        "record_type": "seat",
        "live_strategy_id": _row_get(seat, "id"),
        "winner_id": str(_row_get(seat, "winner_id")),
        "role": _row_get(seat, "role"),
        "account_category": _row_get(seat, "account_category"),
        "account_name": _row_get(seat, "account_name"),
        "deploy_relevance": _deploy_relevance(seat),
        "is_enabled": bool(_row_get(seat, "is_enabled", False)),
        "strategy_type_id": _row_get(seat, "strategy_type_id"),
        "instrument_id": _row_get(seat, "instrument_id"),
        "base_timeframe": base_tf,
        "contract_size": _row_get(seat, "contract_size"),
        "current_stored_status": current_status,
        "recomputed_status": recomputed_status,
        "stored_t0": _row_get(seat, "stored_t0"),
        "stored_t1": _row_get(seat, "stored_t1"),
        "stored_t2": _row_get(seat, "stored_t2"),
        "stored_matched": _row_get(seat, "stored_matched"),
        "stored_regimes": _row_get(seat, "stored_regimes"),
        "stored_pnl_gap": _row_get(seat, "stored_pnl_gap"),
        "t0": result.get("t0", 0),
        "t1": result.get("t1", 0),
        "t2": result.get("t2", 0),
        "matched": result.get("matched", 0),
        "unmatched_bt": result.get("unmatched_bt", 0),
        "unmatched_live": result.get("unmatched_live", 0),
        "matched_unscorable": result.get("matched_unscorable", 0),
        "coverage": result.get("coverage", 0.0),
        "regimes": result.get("regimes", 0),
        "live_pnl": result.get("live_pnl"),
        "bt_pnl": result.get("bt_pnl"),
        "pnl_gap": result.get("pnl_gap"),
        "median_entry_fill_delta_ticks": result.get("median_entry_fill_delta_ticks"),
        "median_exit_fill_delta_ticks": result.get("median_exit_fill_delta_ticks"),
        "median_entry_fill_delta_ticks_raw": result.get("median_entry_fill_delta_ticks_raw"),
        "median_exit_fill_delta_ticks_raw": result.get("median_exit_fill_delta_ticks_raw"),
        # #1245: the second projection. Any key absent HERE arrives as None at the print site
        # even when _result() and the first projection both carry it — the gotcha that cost a
        # full #1244 run. The p95 pair below was already missing; add it with the new keys.
        "entry_fill_delta_p95_ticks": result.get("entry_fill_delta_p95_ticks"),
        "exit_fill_delta_p95_ticks": result.get("exit_fill_delta_p95_ticks"),
        # #1523 (decision 2): the centre-relative sibling, projection 2 — heeding the warning
        # directly above, which is why the print site can render it at all.
        "entry_fill_delta_p95_centered_ticks": result.get("entry_fill_delta_p95_centered_ticks"),
        "exit_fill_delta_p95_centered_ticks": result.get("exit_fill_delta_p95_centered_ticks"),
        "fill_delta_tail_centered": result.get("fill_delta_tail_centered"),
        "fill_delta_median_min_matched": result.get("fill_delta_median_min_matched"),
        "median_gate_active": result.get("median_gate_active"),
        "median_exit_fill_delta_ticks_adj": result.get("median_exit_fill_delta_ticks_adj"),
        "entry_fill_delta_p95_ticks_raw": result.get("entry_fill_delta_p95_ticks_raw"),
        "exit_fill_delta_p95_ticks_raw": result.get("exit_fill_delta_p95_ticks_raw"),
        "exit_fill_delta_p95_ticks_adj": result.get("exit_fill_delta_p95_ticks_adj"),
        "n_exit_adj_selected": result.get("n_exit_adj_selected"),
        "n_scored_pairs": result.get("n_scored_pairs"),
        # #1339: preserve late-entry diagnostics in historical-rescore JSONL (projection 2).
        "late_entry_pairs": result.get("late_entry_pairs"),
        "late_entry_rate": result.get("late_entry_rate"),
        "median_entry_lateness_secs": result.get("median_entry_lateness_secs"),
        "p95_entry_lateness_secs": result.get("p95_entry_lateness_secs"),
        "physical_lag_secs": result.get("physical_lag_secs"),
        # #1323 step 2 (projection 2 — see the #1245 note above: a key absent HERE prints None).
        "tier_timing_lag_secs": result.get("tier_timing_lag_secs"),
        "physical_timing_envelope": result.get("physical_timing_envelope"),
        "timing_demoted_pairs": result.get("timing_demoted_pairs"),
        "exit_model_selected": result.get("exit_model_selected"),
        "n_exit_bracket": result.get("n_exit_bracket"),
        "n_exit_flatten": result.get("n_exit_flatten"),
        "n_exit_unresolved": result.get("n_exit_unresolved"),
        # #1248 (M1): projection 2 of 2 — the one the #1245 note above warns about. Copied from
        # the SAME key tuple as projection 1, so the two cannot drift.
        **{_k: result.get(_k) for _k in BRACKET_FLIP_RESULT_KEYS},
        "stale_status": stale,
        "retry_recommended": retry,
        "candidate_category": "sufficient_evidence" if candidate_sufficient else "evidence_gap",
        "candidate_sufficient": candidate_sufficient,
        "archetype_key": archetype_key,
        "candidate_key": archetype_key,
        "evidence_gap_key": gap_key,
        "has_forward_bench_row": bool(_row_get(seat, "has_forward_bench_row", False)),
        "reason": result.get("reason"),
    }


def _historical_summary_records(row_records):
    status_counts = Counter(r["recomputed_status"] for r in row_records)
    role_counts = Counter(r["role"] for r in row_records)
    stale_count = sum(1 for r in row_records if r["stale_status"])
    retry_count = sum(1 for r in row_records if r["retry_recommended"])

    gap_groups = defaultdict(lambda: {"rows": 0, "matched": 0, "roles": Counter(), "statuses": Counter()})
    candidate_groups = defaultdict(lambda: {"rows": 0, "matched": 0, "t0": 0, "regimes": 0, "roles": Counter(), "statuses": Counter()})
    for r in row_records:
        gap = gap_groups[r["evidence_gap_key"]]
        gap["rows"] += 1
        gap["matched"] += int(r.get("matched", 0) or 0)
        gap["roles"][r["role"]] += 1
        gap["statuses"][r["recomputed_status"]] += 1

        cand = candidate_groups[r["archetype_key"]]
        cand["rows"] += 1
        cand["matched"] += int(r.get("matched", 0) or 0)
        cand["t0"] += int(r.get("t0", 0) or 0)
        cand["regimes"] = max(cand["regimes"], int(r.get("regimes", 0) or 0))
        cand["roles"][r["role"]] += 1
        cand["statuses"][r["recomputed_status"]] += 1

    summary = {
        "record_type": "summary",
        "total": len(row_records),
        "recomputed_status_counts": dict(status_counts),
        "role_counts": dict(role_counts),
        "stale_status_count": stale_count,
        "retry_recommended_count": retry_count,
        "candidate_sufficient_rows": sum(1 for r in row_records if r["candidate_sufficient"]),
    }

    candidate_records = []
    for key, agg in sorted(candidate_groups.items(), key=lambda kv: (-kv[1]["matched"], kv[0])):
        sufficient = (
            agg["matched"] >= DEFAULT_MIN_MATCHED
            and agg["t0"] == 0
            and agg["regimes"] >= DEFAULT_MIN_REGIMES
        )
        candidate_records.append({
            "record_type": "candidate",
            "archetype_key": key,
            "rows": agg["rows"],
            "matched": agg["matched"],
            "t0": agg["t0"],
            "regimes": agg["regimes"],
            "roles": dict(agg["roles"]),
            "recomputed_status_counts": dict(agg["statuses"]),
            "candidate_sufficient": sufficient,
        })

    gap_records = []
    for key, agg in sorted(gap_groups.items(), key=lambda kv: (kv[1]["matched"], kv[0])):
        gap_records.append({
            "record_type": "evidence_gap",
            "evidence_gap_key": key,
            "rows": agg["rows"],
            "matched": agg["matched"],
            "roles": dict(agg["roles"]),
            "recomputed_status_counts": dict(agg["statuses"]),
        })

    return [summary], candidate_records, gap_records


def _write_historical_report(path, row_records):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    summary_records, candidate_records, gap_records = _historical_summary_records(row_records)
    with open(path, "w", encoding="utf-8") as fh:
        for record in row_records:
            fh.write(_json_dump(record) + "\n")
        for record in summary_records:
            fh.write(_json_dump(record) + "\n")
        for record in candidate_records:
            fh.write(_json_dump(record) + "\n")
        for record in gap_records:
            fh.write(_json_dump(record) + "\n")
    return {
        "summary": summary_records[0],
        "candidates": candidate_records,
        "gaps": gap_records,
    }


def _seat_to_dict(seat, db, window_start_base, target_date, args=None):
    sid = _row_get(seat, "id")
    # #666: args carries --cross-seat-fills. Default None (no args) -> single-seat path, so any
    # caller/test that omits args keeps the historical behaviour byte-identical.
    window_start, roundtrips = _load_roundtrips_for_seat(
        db, sid, _row_get(seat, "winner_id"),
        _row_get(seat, "execution_evidence_reset_at"), window_start_base, args, seat=seat,
    )
    return {
        "id": sid,
        "execution_status": _row_get(seat, "execution_status"),
        "winner_id": _row_get(seat, "winner_id"),
        "sim_account_id": _row_get(seat, "sim_account_id"),
        "contract_size": _row_get(seat, "contract_size"),
        "role": _row_get(seat, "role"),
        "is_enabled": _row_get(seat, "is_enabled"),
        "account_category": _row_get(seat, "account_category"),
        "account_name": _row_get(seat, "account_name"),
        "base_timeframe": _row_get(seat, "base_timeframe"),
        "stored_t0": _row_get(seat, "stored_t0"),
        "stored_t1": _row_get(seat, "stored_t1"),
        "stored_t2": _row_get(seat, "stored_t2"),
        "stored_matched": _row_get(seat, "stored_matched"),
        "stored_regimes": _row_get(seat, "stored_regimes"),
        "stored_pnl_gap": _row_get(seat, "stored_pnl_gap"),
        "has_forward_bench_row": _row_get(seat, "has_forward_bench_row"),
        "execution_evidence_reset_at": _row_get(seat, "execution_evidence_reset_at"),
        "session_entry_model": _row_get(seat, "session_entry_model", "calendar_day"),
        "entry_timing_mode": _row_get(seat, "entry_timing_mode"),
        "evidence_entry_model": _row_get(seat, "evidence_entry_model"),
        "strategy_type_id": _row_get(seat, "strategy_type_id"),
        "instrument_id": _row_get(seat, "instrument_id"),
        "parameters": _row_get(seat, "parameters"),
        # #590: thread the seat's live session window so compute_seat_verdict can filter the
        # backtest counterfactual to entries the live executor could actually take.
        # best_session is threaded for diagnostics only — #593 stopped _resolve_live_session
        # from consulting it (the executor never does), so session resolution now derives
        # solely from session_start/session_end/trading_days (executor-mirror invariant).
        "session_start": _row_get(seat, "session_start"),
        "session_end": _row_get(seat, "session_end"),
        "trading_days": _row_get(seat, "trading_days"),
        "best_session": _row_get(seat, "best_session"),
        "live_roundtrips": roundtrips,
        "window_start": window_start,
        "target_date": target_date,
    }


def _seat_error_defer(seat, error) -> dict:
    return _defer_result_dict(seat, f"defer: compute exception: {error}", True)


def preload_bars(seats: list[dict]) -> None:
    """Load each distinct instrument once before fork so workers inherit the cache."""
    from src.data.loader import DataLoader

    symbols = sorted({str(s["instrument_id"]).split(".")[0].upper() for s in seats})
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
        print(f"ALARM: systemic execution verification preload failure — loaded 0/{len(symbols)} "
              f"instruments; workers will cold-load concurrently")


def _prepare_for_fork(seats: list[dict]) -> None:
    from src.database.connection import sync_engine

    sync_engine.dispose()
    preload_bars(seats)


def _compute_all_seat_verdicts_with_executor(
    seats: list[dict], args, slippage_eta, executor, *, broke_out=None
) -> list[dict]:
    """Compute one chunk across the worker pool, placing each result at its INPUT index.

    FAIL-CLOSED on a pool break (#618). If the pool dies (``BrokenProcessPool``), the
    completed pool results are KEPT and every unfilled slot is ERROR-DEFERRED
    (``is_error_defer=True``) in the parent — NEVER recomputed inline. A ``BrokenProcessPool``
    is most often a worker dying, and that death can be a deterministic per-item native
    crash/OOM; recomputing the poison seat INLINE in the parent would re-crash the parent
    (a native segfault is uncatchable by the surrounding ``try/except``) and zero the whole
    run. Deferred gap seats re-score next cron and feed the systemic-break alarm. When a
    break is observed and ``broke_out`` is provided, ``True`` is appended to it so ``main()``
    can null the (dead) executor and route subsequent chunks down the clean serial path —
    one "degraded to serial" signal, no per-chunk re-warn (#614 fix 1)."""
    results: list = [None] * len(seats)
    compute_one = partial(compute_seat_verdict, args=args, slippage_eta=slippage_eta)
    pool_broke = False
    try:
        fut_to_idx = {}
        for i, seat in enumerate(seats):
            try:
                fut_to_idx[executor.submit(compute_one, seat)] = i
            except BrokenProcessPool:
                pool_broke = True
                break
            except Exception as e:
                results[i] = _seat_error_defer(seat, f"worker: {e}")
        for fut in as_completed(fut_to_idx):
            i = fut_to_idx[fut]
            try:
                results[i] = fut.result()
            except BrokenProcessPool:
                pool_broke = True
                break
            except Exception as e:
                results[i] = _seat_error_defer(seats[i], f"worker: {e}")
    except BrokenProcessPool:
        pool_broke = True

    # Fail-closed (#618): keep completed pool results; error-defer every unfilled slot.
    # NEVER inline-recompute a gap seat — a deterministic worker-killing input would
    # re-crash the parent and zero the run. Gap seats only exist when pool_broke is True.
    if pool_broke:
        print("ALARM: systemic execution verification worker pool broke (BrokenProcessPool) — "
              "affected seats error-deferred (fail-closed, #618)")
        if broke_out is not None:
            broke_out.append(True)
        for i, seat in enumerate(seats):
            if results[i] is None:
                results[i] = _seat_error_defer(
                    seat, "pool_broke: gap item error-deferred (fail-closed, #618)")

    assert all(r is not None for r in results), "compute_all_seat_verdicts: result gap"
    return results


def compute_all_seat_verdicts(seats: list[dict], args, slippage_eta, workers: int) -> list[dict]:
    """Compute seat verdicts in INPUT ORDER, optionally across worker processes."""
    if workers <= 1:
        results = []
        for seat in seats:
            try:
                results.append(compute_seat_verdict(seat, args, slippage_eta))
            except Exception as e:
                results.append(_seat_error_defer(seat, e))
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
        return _compute_all_seat_verdicts_with_executor(seats, args, slippage_eta, executor)
    except BrokenProcessPool:
        print("ALARM: systemic execution verification worker pool broke (BrokenProcessPool) — "
              "all seats error-deferred (fail-closed, #618)")
        results = [_seat_error_defer(seat, "pool_broke: error-deferred (fail-closed, #618)")
                   for seat in seats]
        assert all(r is not None for r in results), "compute_all_seat_verdicts: result gap"
        return results
    finally:
        try:
            executor.shutdown(wait=True)
        except BrokenProcessPool:
            pass  # broken-pool teardown noise; the break is already handled fail-closed above


# ═══════════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════════

def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Verify per-seat execution fidelity from nt_executions ground truth.")
    parser.add_argument("--strategy-id", type=int, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS,
                        help="legacy knob retained for compatibility; #589 evaluation/load "
                             "span is driven by --match-staleness-days")
    parser.add_argument("--match-staleness-days", type=int, default=DEFAULT_MATCH_STALENESS_DAYS,
                        help="load/filter span for rolling last-N matched evidence (issue #589)")
    parser.add_argument("--min-matched", type=int, default=DEFAULT_MIN_MATCHED)
    parser.add_argument("--t1-rate", type=float, default=DEFAULT_T1_RATE_THRESHOLD)
    parser.add_argument("--min-regimes", type=int, default=DEFAULT_MIN_REGIMES)
    parser.add_argument("--min-sessions", type=int, default=DEFAULT_MIN_SESSIONS)
    parser.add_argument("--band-ticks", type=int, default=DEFAULT_BAND_TICKS)
    parser.add_argument("--timing-tol-secs", type=int, default=DEFAULT_TIMING_TOL_SECS)
    parser.add_argument("--coverage-min", type=float, default=DEFAULT_COVERAGE_MIN,
                        help="minimum backtest-coverage fraction matched/(matched+unmatched_bt) "
                             "below which a seat DEFERS (issue #507)")
    parser.add_argument("--unmatched-live-rate-max", type=float, default=DEFAULT_UNMATCHED_LIVE_RATE_MAX,
                        help="max unmatched_live/(matched+unmatched_live) above which a seat DEFERS "
                             "— guards against overtrading bypassing the T0 check (issue #507)")
    parser.add_argument("--uncomputable-rate-max", type=float, default=DEFAULT_UNCOMPUTABLE_RATE_MAX,
                        help="max matched_unscorable/(matched+matched_unscorable) above which a seat "
                             "DEFERS — fraction of the seat's BT-paired trades that are single-leg/"
                             "uncomputable (unverifiable fidelity). Paired-uncomputable trades are "
                             "excluded from scoring (not error-deferred); unpaired ones still feed "
                             "unmatched_live overtrading. Replaces any-uncomputable->defer (#690/#704)")
    parser.add_argument("--fidelity-fraction", type=float, default=DEFAULT_FIDELITY_FRACTION,
                        help="#736 L2 realized-P&L gate: live net P&L must be >= this fraction of "
                             "the BT-counterfactual net P&L (only enforced when BT net P&L > 0). "
                             "Replaces the #718-validated mis-specified t1_rate tick-band gate; "
                             "t1_rate/T2 demoted to diagnostics (default 0.70)")
    parser.add_argument("--min-live-pnl", type=float, default=DEFAULT_MIN_LIVE_PNL,
                        help="#736 L2 realized-P&L gate: live net realized P&L (per-contract, "
                             "size-normalized) must be strictly ABOVE this floor (default 0.0 — "
                             "a net-negative seat exec_fails regardless of t1_rate)")
    parser.add_argument("--max-fill-delta-ticks", type=float, default=DEFAULT_MAX_FILL_DELTA_TICKS,
                        help="#835 (H9) L2 P&L-ORTHOGONAL fidelity gate: |median SIGNED adverse "
                             "fill delta| (ticks, basis-corrected) on EITHER leg (entry/exit) must "
                             "be within this band or the seat exec_fails — catches a sloppy-fill "
                             "seat that verifies on a favorable market streak (winner's curse). "
                             "Median cancels symmetric copy-lag noise; only a drifted center fails. "
                             "Default = --band-ticks")
    parser.add_argument("--fill-delta-tail-mult", type=float, default=DEFAULT_FILL_DELTA_TAIL_MULT,
                        dest="fill_delta_tail_mult",
                        help="#1174 (§3c) fill-delta TAIL guard: p95(|per-leg fill delta|) must be "
                             "within this multiple of --max-fill-delta-ticks (band) on EITHER leg or "
                             "the seat exec_fails — catches a fat adverse slippage tail the median "
                             "hides. Pure-fidelity replacement for the removed #736 P&L gate. "
                             "Default = 4.0x band (calibrated from the #1174 §6 dry-run).")
    parser.add_argument("--fill-delta-tail-min-matched", type=int,
                        default=DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED,
                        dest="fill_delta_tail_min_matched",
                        help="#1178: min matched round-trips before the #9b fill-delta TAIL guard "
                             "gates. Below this floor the p95 is outlier-sensitive (p95 ≈ the single "
                             "worst fill at small N), so the tail check is a no-op (p95 recorded as a "
                             "diagnostic; median + coverage/unmatched-live gates still apply). "
                             "Default = 20.")
    parser.add_argument("--fill-delta-tail-centered", action="store_true",
                        dest="fill_delta_tail_centered",
                        help="#1523 (decision 2): gate the #9b fill-delta TAIL guard on "
                             "p95(|delta - median|) — dispersion around the SEAT'S OWN median — "
                             "instead of the zero-anchored p95(|delta|), making the tail measure "
                             "genuinely independent of the centre the median gate already owns. "
                             "OFF by default: the median gate returns FIRST, so the tail guard is "
                             "only reachable when |median| <= --max-fill-delta-ticks, which bounds "
                             "the difference between the two measures to one band of a four-band "
                             "threshold. Measured on production it moves ZERO seats. The centred "
                             "p95 is recorded on BOTH paths regardless of this flag; flipping the "
                             "default needs an FP/FN run against #1256's labeled corpus (#1246), "
                             "never a graduation count.")
    parser.add_argument("--fill-delta-median-min-matched", type=int,
                        default=DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED,
                        dest="fill_delta_median_min_matched",
                        help="#1393: min matched round-trips before a median fill-delta band "
                             "breach can exec_fail. Below this floor a breach DEFERS (rather "
                             "than skipping the median gate) so a 10..19-pair seat cannot "
                             "reach execution_verified without fill-delta evidence. Default = 20.")
    parser.add_argument("--legacy-timing-envelope", action="store_true",
                        help="#1323 step 2: judge tier TIMING against the bar-wide pairing "
                             "window again (pre-#1323-step-2 behaviour, under which a "
                             "full-bar-late entry scores on-time). Pairing is unaffected "
                             "either way. One-command rollback.")
    parser.add_argument("--no-evidence-based-fill-model", action="store_true",
                        help="#1247: restore the pre-#1247 per-pair min(|raw|,|adjusted|) "
                             "fill-delta mixture on BOTH legs. Rollback lever only — the "
                             "mixture is not order-safe and both false-fails and masks "
                             "genuine divergence. Kept for one nightly comparison cycle.")
    parser.add_argument("--dump-pairs", action="store_true",
                        help="#1245: print one PAIR line per scored pair (both sides' prices, "
                             "session basis, raw + adjusted per-leg deltas, the gated values the "
                             "verdict actually scored (d_e_gate/d_x_gate, #1265), timing gap) so "
                             "a breach is attributable without patching this file. Observability "
                             "only — no verdict changes. Off by default (no output).")
    # #1248 (M1) — bracket-outcome flip classification. The CLASSIFIER always runs and its
    # counts always ride into the result/reason; only the EXCLUSION is flag-gated, and it is
    # OFF by default. That is the money-path rollout contract from #1248: land behind a flag,
    # run one nightly cycle with both paths, compare, then remove the flag. A default-ON
    # exclusion would loosen a live promotion gate the moment this merged, with no comparison.
    # It also stays off on the EVIDENCE now: scripts/score_bracket_flip_exclusion.py scored the
    # flip-only counterfactual against #1256's labeled corpus and its false-positive rate (0.15,
    # 3/20) still exceeds the 0.05 SLO — see docs/forward-testing/
    # 1248-bracket-flip-exclusion-counterfactual.md. Not just unproven; measured and short.
    parser.add_argument("--bracket-flip-exclusion", action="store_true",
                        help="#1248: EXCLUDE bracket-outcome flips (backtest and live resolved "
                             "opposite legs of the same bracket — one hit TP, the other hit SL) "
                             "from the fill-delta accumulators. A flip mechanically produces an "
                             "exit delta of tp_ticks + sl_ticks with PERFECT fills, so every "
                             "seat whose bracket sums above the tail threshold (32t) breaches on "
                             "every flip regardless of fill quality. Off by default: the flip "
                             "counts are recorded on both paths so one nightly cycle can compare "
                             "them before this becomes the default.")
    # #1523: the same removal for the WIDER bracket-outcome class the flip predicate misses —
    # pairs where one side pinned a bracket leg and the other resolved something else. Its own
    # flag, so --bracket-flip-exclusion keeps its exact #1248 meaning and the two counterfactuals
    # can be scored independently against #1256's labeled corpus. OFF by default for the same
    # money-path reason: this is a fidelity gate's matching behaviour, and #1246's standing
    # guardrail is to judge a gate change by FP/FN against the labeled set, never by how many
    # seats graduated. The counts ride into every reason string on both paths regardless.
    parser.add_argument("--bracket-divergence-exclusion", action="store_true",
                        help="#1523: EXCLUDE the wider bracket-OUTCOME divergence class (the LIVE "
                             "side pinned a bracket leg and the backtest resolved a different "
                             "one) from the fill-delta accumulators. A superset of "
                             "--bracket-flip-exclusion. On the production bench these are 352 of "
                             "1094 scored pairs against 30 flips, and the 322 non-flip ones are "
                             "one-directional BY CONSTRUCTION: once live pins a leg the anchored "
                             "delta reduces to bt_move - live_move, so the sign is decided by "
                             "which side of that constant the backtest landed, not by fill "
                             "quality (production: 322/322 with bt_move < live_move). Pairs where "
                             "the BACKTEST pinned the leg and live did not are NOT excluded — "
                             "there the delta does measure the live exit, and that is where an "
                             "adverse stop fill presents. Off by default — judge it by FP/FN "
                             "against #1256's labeled corpus first.")
    # #1525: per-direction fill-delta basis. OFF by default, and unlike #1248/#1523 this one is
    # off on a MEASURED REFUTATION of its own headline, not merely for want of calibration.
    # #1525 reported a 43% cut in the median |entry delta| of direction-mixed sessions. Scored
    # against a size-matched RANDOM 2-way split of the same sessions (the degrees-of-freedom
    # null — fitting two medians instead of one shrinks residuals no matter what the split
    # means), the direction split is indistinguishable from chance on the CENTRE at every floor:
    # p = 0.46 / 0.22 / 0.92 / 0.93 at floors 1 / 2 / 3 / 5, and at floors >= 3 it is WORSE than
    # the null. The whole reported centre gain came from direction groups of size 1-2, which are
    # the self-fitting case the floor now forbids. What DOES survive the null is the TAIL:
    # p95 |entry delta| 128.55t observed vs a 141.75t null mean at floor 3 (p = 0.004, deployed
    # 139.01t). So the mechanism is real but ~3x smaller than filed and lives somewhere the
    # median gate never looks. Reproduce with scripts/score_basis_split_null.py; full numbers in
    # docs/forward-testing/1525-basis-split-null-model.md.
    parser.add_argument("--per-direction-basis", action="store_true",
                        help="#1525: derive the per-session fill-delta basis SEPARATELY for the "
                             "long and the short pairs of a direction-mixed session. Off by "
                             "default: the centre improvement this was filed for does not beat a "
                             "size-matched random split of the same sessions (p=0.92 at the "
                             "default floor) — it is a degrees-of-freedom artifact. Only the p95 "
                             "TAIL effect survives the null (p=0.004). Judge it by FP/FN against "
                             "#1256's labeled corpus before making it the default.")
    parser.add_argument("--per-direction-basis-min-pairs", type=int,
                        default=DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS,
                        dest="per_direction_basis_min_pairs",
                        help="#1525: minimum pairs one direction must contribute inside a session "
                             "before it may carry its own basis. Below the floor that direction "
                             "keeps the session-wide basis (fail-closed). A group of 1 would set "
                             "the band centre to its own entry diff and score a delta of exactly "
                             "0 — clamped to a minimum of 2 regardless of what is passed. "
                             f"Default {DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS}.")
    parser.add_argument("--bracket-flip-tol-ticks", type=float,
                        default=DEFAULT_BRACKET_FLIP_TOL_TICKS,
                        help="#1248: tolerance (ticks) when matching a realized move to a "
                             "configured bracket leg. The geometry is exact to the tick on real "
                             "data; this only absorbs fill rounding. "
                             f"Default {DEFAULT_BRACKET_FLIP_TOL_TICKS}.")
    parser.add_argument("--bracket-flip-asymmetry-max", type=float,
                        default=DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX,
                        help="#1248: max flip-direction skew (majority direction / total flips, "
                             "0.5 = symmetric, 1.0 = entirely one-sided) before exec_failed. A "
                             "one-sided split is the signature of a mis-placed bracket offset; a "
                             "symmetric one is ordinary strategy variance. UNSET by default — "
                             "the threshold must come from #1246's labeled set, which does not "
                             "exist yet, and inventing one is how #1197 went wrong.")
    parser.add_argument("--bracket-flip-asymmetry-min-flips", type=int,
                        default=DEFAULT_BRACKET_FLIP_ASYMMETRY_MIN_FLIPS,
                        help="#1248: minimum flips before the asymmetry gate can fire (small-N "
                             "floor, same discipline as --fill-delta-tail-min-matched). "
                             f"Default {DEFAULT_BRACKET_FLIP_ASYMMETRY_MIN_FLIPS}.")
    parser.add_argument("--no-session-filter", action="store_true",
                        help="disable the #590 live-session filter on backtest entries (revert to "
                             "counting off-session backtest signals as unmatched_bt; for delta measurement)")
    parser.add_argument("--cross-seat-fills", action="store_true",
                        help="#666: union live fills across ALL seats (enabled or disabled) "
                             "sharing the seat's winner_id (same strategy+instrument, "
                             "account-agnostic executor path) "
                             "instead of the seat's own live_strategy_id only — lets a freshly "
                             "enrolled bench seat inherit a live sibling's full fill history to "
                             "reach min_matched. Per-sibling evidence-epoch flooring preserved; "
                             "size fidelity scored per source seat. Default OFF (validate first).")
    parser.add_argument("--include-failed", action="store_true",
                        help="include enabled role='bench' exec_failed seats in the default cohort "
                             "for re-verification triage. Does not include quarantined or "
                             "grandfathered seats; --strategy-id still loads any single row.")
    parser.add_argument("--live-monitor", action="store_true",
                        help="#725 AC-7: L3 post-promotion fidelity monitor. Scores role='live' "
                             "is_enabled seats with the SAME T0/T1/P&L engine and auto-demotes a "
                             "breached canary back to L2/quarantined (flag-gated, observe-only by "
                             "default). Mutually exclusive with the default role='bench' cohort.")
    parser.add_argument("--enable-autodemote", action="store_true",
                        help="#725: force-enable auto-demote for THIS --live-monitor run, "
                             "overriding ft_pipeline_config.l3_monitor_autodemote_enabled (which "
                             "defaults FALSE = observe-only). Used by the AC-7 fixture test. "
                             "--dry-run overrides it.")
    parser.add_argument("--historical-rescore", action="store_true",
                        help="#960: read-only historical re-score/report mode. Loads historical "
                             "role='bench' and role='live' seats with usable real fills, excludes "
                             "role='test' and pre_session_test fills, recomputes verdicts with the "
                             "same pairing engine, writes JSONL, and never persists live_strategy "
                             "status changes.")
    parser.add_argument("--historical-report-jsonl", default=None,
                        help="#960: JSONL output path for --historical-rescore. Defaults to "
                             "./reports/execution_verify_historical_<utc>.jsonl")
    parser.add_argument("--dry-run", action="store_true",
                        help="suppress ALL persistence in every mode, including --live-monitor "
                             "auto-demote; overrides ft_pipeline_config.l3_monitor_autodemote_enabled "
                             "and --enable-autodemote.")
    parser.add_argument("--workers", type=int, default=1, help="Backtest compute worker processes")
    parser.add_argument("--chunk-size", type=int, default=10,
                        help="Seats per compute/persist chunk")
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.chunk_size < 1:
        parser.error("--chunk-size must be >= 1")
    if args.match_staleness_days < 1:
        parser.error("--match-staleness-days must be >= 1")
    return args


def _read_l3_config(db):
    """#725: read L3-monitor flags from ft_pipeline_config (single row id=TRUE).

    FAIL-SAFE DIRECTION (ISA Decisions / #550): on a missing row OR any read error,
    return OBSERVE-ONLY (autodemote disabled, multiplier 1.0) and emit an ALARM token.
    We NEVER fail toward auto-demoting — a config-read failure must not mass-disable the
    LIVE fleet. The safe failure for a money-path *disable* action is to NOT act + escalate.
    """
    from sqlalchemy import text
    default = {"autodemote_enabled": False, "fleet_sla": 0.50,
               "tighten_multiplier": 1.0, "config_ok": False}
    try:
        row = db.execute(text(
            "SELECT l3_monitor_autodemote_enabled, l3_fleet_match_rate_sla, "
            "l2_gate_tighten_multiplier FROM ft_pipeline_config WHERE id = TRUE"
        )).fetchone()
        if row is None:
            print("ALARM: l3_monitor — ft_pipeline_config row missing; "
                  "failing to OBSERVE-ONLY (no auto-demote)")
            return default
        return {
            "autodemote_enabled": bool(row[0]),
            "fleet_sla": float(row[1]) if row[1] is not None else 0.50,
            "tighten_multiplier": float(row[2]) if row[2] is not None else 1.0,
            "config_ok": True,
        }
    except Exception as exc:
        print(f"ALARM: l3_monitor — ft_pipeline_config read failed ({exc}); "
              "failing to OBSERVE-ONLY (no auto-demote)")
        return default


def _l3_audit(db, sid, verdict, action, t0, t1, t2, matched, coverage, reason):
    """Insert one l3_fidelity_events row. Never blocks the run; a write failure is
    counted by the caller via the returned bool."""
    from sqlalchemy import text
    try:
        db.execute(text(
            "INSERT INTO l3_fidelity_events "
            "(live_strategy_id, verdict, action, t0_count, t1_count, t2_count, "
            " matched_trades, coverage, reason) "
            "VALUES (:sid,:vd,:ac,:t0,:t1,:t2,:m,:cov,:rs)"
        ), {"sid": sid, "vd": verdict, "ac": action, "t0": t0, "t1": t1, "t2": t2,
            "m": matched, "cov": coverage, "rs": reason})
        db.commit()
        return True
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        print(f"⚠ l3_monitor audit insert failed (action={action} seat={sid}): {exc}")
        return False


def l3_unmonitorable_alarm_line(unmonitorable, total, fleet_match_rate, fleet_sla,
                                deferred_with_signal):
    """#1160/#1376/#1410: decide the unmonitorable-fleet message.

    A high unmonitorable share is BENIGN evidence-starvation (thin live volume → seats defer to
    'verifying') UNLESS the actually-scored fleet ALSO breaches the SLA. Only a real fleet breach
    escalates to 'ALARM: l3_monitor' (which l3-monitor-wrapper.sh greps to fire the SYSTEMIC
    telegram); a healthy measured fleet match rate emits a non-alarming NOTE instead.

    #1410: an absent rate alone is not uniformly systemic. `fleet_match_rate is None` with
    `deferred_with_signal > 0` means deferred seats carried real signal volume but none was
    verifiable: a monitoring blackout that ALARMs, matching the `sla_breach` audit row the
    callsite writes. With no deferred signal anywhere, it is a zero-opportunity night that NOTES,
    matching the callsite writing no audit row. `deferred_with_signal` is required without a
    default on purpose, so an un-updated consumer fails loud rather than silently choosing an
    alarm branch. Returns the line to print, or None when the >50% threshold is not met.
    """
    if not total or (unmonitorable / total) <= 0.5:
        return None
    rate_str = ("%.3f" % fleet_match_rate) if fleet_match_rate is not None else "n/a"
    if fleet_match_rate is None:
        if deferred_with_signal > 0:
            return (f"ALARM: l3_monitor — {unmonitorable}/{total} live seats unmonitorable "
                    f"(insufficient live evidence) AND fleet match rate UNMEASURABLE "
                    f"(0 verdict-scored seats); post-promotion fidelity cannot be attested")
        return (f"NOTE: l3_monitor — {unmonitorable}/{total} live seats unmonitorable "
                f"(insufficient live evidence); benign zero-opportunity night — fleet match rate "
                f"{rate_str} (0 verdict-scored seats) and no deferred seat carried any signal, "
                f"so there is nothing to attest and no breach was audited")
    if fleet_match_rate < fleet_sla:
        return (f"ALARM: l3_monitor — {unmonitorable}/{total} live seats unmonitorable "
                f"(insufficient live evidence) AND fleet match rate {rate_str} below SLA "
                f"{fleet_sla:.3f}; post-promotion fidelity cannot be attested")
    return (f"NOTE: l3_monitor — {unmonitorable}/{total} live seats unmonitorable "
            f"(insufficient live evidence); benign thin-volume defer — fleet match rate "
            f"{rate_str} not below SLA {fleet_sla:.3f}, not a systemic breach")


def run_l3_monitor(results, args):
    """#725 AC-7: L3 post-promotion fidelity monitor decision pass.

    `results` are verdict dicts already produced by the SAME execution_verify engine over
    the role='live' is_enabled cohort. This pass applies:
      * breach (quarantined [T0>0] / exec_failed [T1 low]) -> auto-demote via the
        demote_live_strategy() SQL fn (shared advisory lock + #83 open-position guard),
        gated by ft_pipeline_config.l3_monitor_autodemote_enabled OR --enable-autodemote.
        Observe-only mode audits the would-be demote and mutates nothing.
      * verifying (insufficient live evidence) -> no demote; counted; fleet ALARM if systemic.
      * execution_verified -> healthy; counted.
      * fleet match rate < SLA -> sla_breach audit; tighten the L2 gate multiplier (gated;
        observe-only recommends). Returns 0 (clean) or 1 (systemic write/audit failure).
    """
    from sqlalchemy import text
    from src.database.connection import SyncSessionLocal

    db = SyncSessionLocal()
    demoted = deferred = observed = healthy = unmonitorable = breaches = 0
    write_failures = 0
    try:
        cfg = _read_l3_config(db)
        dry_run = bool(getattr(args, "dry_run", False))
        autodemote_requested = (
            cfg["autodemote_enabled"] or bool(getattr(args, "enable_autodemote", False))
        )
        # #1253: --dry-run HARD-WINS. A flag named --dry-run must never write, and this branch
        # (unlike the bench _persist path) previously ignored it — 12 live seats were demoted by a
        # "dry" run on 2026-07-25. The config flag AND --enable-autodemote are both overridden.
        autodemote = autodemote_requested and not dry_run

        def _audit(*a, **kw):
            """#1253: under --dry-run, audit rows are printed, never written."""
            if dry_run:
                action = kw.get("action", a[3] if len(a) > 3 else "unknown")
                print(f"DRY-RUN: would audit l3_fidelity_events action={action}")
                return True
            return _l3_audit(*a, **kw)

        # A config-read failure left a durable trace: audit 'config_error' so the fail-safe
        # (observe-only) trigger is visible in l3_fidelity_events, not just in stdout.
        if not cfg["config_ok"]:
            if not _audit(db, None, "config", "config_error", None, None, None, None, None,
                          "ft_pipeline_config read failed/missing — failed to OBSERVE-ONLY"):
                write_failures += 1
        # --enable-autodemote is an explicit per-run OPERATOR override (used by the AC-7 fixture
        # and deliberate manual runs); it intentionally takes effect even if the config flag is
        # off. The "NEVER fail toward auto-demoting" guarantee scopes to the CONFIG-DRIVEN path
        # (nightly prod, which never passes this flag): a config-read failure yields observe-only.
        # --dry-run outranks both this explicit override and the config-driven path.

        candidates = sum(1 for r in results if r.get("status") in ("quarantined", "exec_failed"))
        if autodemote:
            print(f"⚠ WILL MUTATE: {candidates} candidate seat(s) eligible for auto-demote "
                  "(live money path; --dry-run NOT set)")
        elif dry_run and autodemote_requested:
            print(f"DRY-RUN: autodemote SUPPRESSED — {candidates} candidate seat(s) would have "
                  "been eligible")

        # #1376: Fleet coverage is a FIDELITY metric, not a raw-load metric. The old
        # population accepted every seat with a non-zero matched + unmatched_bt counter,
        # including seats whose own scorer returned `verifying` because they did not reach
        # min_matched. A deferred seat has no selected pair, so accumulate_window leaves
        # span_start_date as None and its unmatched_bt is counted across the entire loaded
        # 90-day span — unbounded by any actual evidence window. That made absence of live
        # evidence look like a fidelity failure: the measured 2026-08-01 live fleet read
        # 0.233 under the contaminated population but 0.833 over the seats that produced a
        # real fidelity verdict. Only execution_verified, exec_failed, and quarantined have
        # such a verdict; `verifying` is explicitly insufficient evidence and is excluded.
        # Keep the non-zero counterfactual guard: a verdict-bearing zero-opportunity seat
        # contributes neither numerator nor denominator.
        verdict_statuses = ("execution_verified", "exec_failed", "quarantined")
        cov_seats = [
            r for r in results
            if r.get("status") in verdict_statuses
            and (int(r.get("matched", 0)) + int(r.get("unmatched_bt", 0))) > 0
        ]
        deferred_cov_seats = [
            r for r in results
            if r.get("status") == "verifying"
            and (int(r.get("matched", 0)) + int(r.get("unmatched_bt", 0))) > 0
        ]
        deferred_excluded = len(deferred_cov_seats)
        deferred_unpaired_bt = sum(
            int(r.get("unmatched_bt", 0)) for r in deferred_cov_seats
        )
        tot_matched = sum(int(r.get("matched", 0)) for r in cov_seats)
        tot_bt = sum(int(r.get("matched", 0)) + int(r.get("unmatched_bt", 0)) for r in cov_seats)
        fleet_match_rate = (tot_matched / tot_bt) if tot_bt > 0 else None

        for r in results:
            sid = r["id"]
            status = r["status"]
            t0 = int(r.get("t0", 0)); t1 = int(r.get("t1", 0)); t2 = int(r.get("t2", 0))
            matched = int(r.get("matched", 0))
            coverage = r.get("coverage")

            if status in ("quarantined", "exec_failed"):
                breaches += 1
                target = "quarantined" if status == "quarantined" else "verifying"
                reason = f"L3 fidelity breach: {status} ({r.get('reason', '')})"
                if autodemote:
                    try:
                        row = db.execute(text(
                            "SELECT id, demoted, reason FROM demote_live_strategy("
                            ":id,:ts,:vd,:rs,:t0,:t1,:t2,:m,:cov,:actor)"
                        ), {"id": sid, "ts": target, "vd": status, "rs": reason,
                            "t0": t0, "t1": t1, "t2": t2, "m": matched,
                            "cov": coverage, "actor": "l3_monitor"}).fetchone()
                        db.commit()
                        if row is not None and row[1]:
                            demoted += 1
                            print(f"L3 DEMOTE seat {sid}: {row[2]} "
                                  f"(verdict={status} t0={t0} t1={t1} matched={matched})")
                        else:
                            deferred += 1
                            print(f"L3 DEFER  seat {sid}: {row[2] if row else 'no-op'}")
                    except Exception as exc:
                        try:
                            db.rollback()
                        except Exception:
                            pass
                        write_failures += 1
                        print(f"⚠ l3_monitor demote failed for seat {sid} — rolled back: {exc}")
                else:
                    observed += 1
                    if not _audit(db, sid, status, "observed", t0, t1, t2, matched,
                                  coverage, f"observe-only: would demote to {target} ({reason})"):
                        write_failures += 1
                    print(f"L3 OBSERVE seat {sid}: would demote to {target} (verdict={status})")
            elif status == "verifying":
                unmonitorable += 1
                print(f"L3 seat {sid}: verifying (insufficient live evidence) — {r.get('reason','')}")
            else:
                healthy += 1

        # Fleet-fidelity SLA (#725): aggregate gate on the live fleet's match rate.
        sla_action = "n/a"
        if fleet_match_rate is not None and fleet_match_rate < cfg["fleet_sla"]:
            reason = (f"L3 fleet match rate {fleet_match_rate:.3f} < SLA {cfg['fleet_sla']:.3f} "
                      f"over {len(cov_seats)} verdict-scored live seat(s)")
            if deferred_excluded > 0:
                reason += (
                    f" ({deferred_excluded} deferred seat(s) with "
                    f"{deferred_unpaired_bt} unpaired backtest signal(s) excluded — "
                    "insufficient live evidence, not a fidelity signal)"
                )
            if not _audit(db, None, "fleet", "sla_breach", None, None, None,
                          tot_matched, fleet_match_rate, reason):
                write_failures += 1
            if autodemote:
                # Tighten the per-strategy L2 gate (raise multiplier). BLAST RADIUS: every
                # future bench graduation candidate (the L2 scorer multiplies its t1_rate
                # threshold by this). Bounded raise (2% step, hard cap 1.10) so a fleet dip
                # can't runaway-tighten the whole pipeline. Gated behind autodemote so the
                # global backstop stays dormant in prod until deliberate cutover.
                new_mult = min(1.10, round(cfg["tighten_multiplier"] * 1.02, 4))
                try:
                    db.execute(text(
                        "UPDATE ft_pipeline_config SET l2_gate_tighten_multiplier=:m, "
                        "updated_at=NOW() WHERE id=TRUE"
                    ), {"m": new_mult})
                    db.commit()
                    sla_action = f"tightened L2 multiplier -> {new_mult}"
                except Exception as exc:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    write_failures += 1
                    sla_action = f"tighten FAILED: {exc}"
            else:
                sla_action = "observe-only: would tighten L2 gate"
            print(f"L3 FLEET SLA BREACH: {reason} — {sla_action}")
        elif fleet_match_rate is None and deferred_excluded > 0:
            # #1376: no verdict-scored seat means the fleet produced NO fidelity evidence.
            # This is a breach audit, not a rate breach: do not tighten L2 because there is no
            # measured rate to justify changing a fleet-wide promotion gate.
            breaches += 1
            reason = (
                "L3 fleet match rate UNMEASURABLE — 0 verdict-scored live seat(s); "
                f"{deferred_excluded} deferred seat(s) with {deferred_unpaired_bt} "
                "unpaired backtest signal(s) produced no fidelity evidence"
            )
            if not _audit(db, None, "fleet", "sla_breach", None, None, None,
                          tot_matched, fleet_match_rate, reason):
                write_failures += 1
            sla_action = "unmeasurable: 0 verdict-scored seats"
            print(f"L3 FLEET SLA BREACH: {reason} — {sla_action}")

        total = len(results)
        autodemote_summary = (
            "False (suppressed by --dry-run)"
            if dry_run and autodemote_requested else str(autodemote)
        )
        print("L3_MONITOR_SUMMARY")
        print(f"total={total} breaches={breaches} demoted={demoted} "
              f"deferred_open_position={deferred} observed={observed} healthy={healthy} "
              f"verifying={unmonitorable} fleet_match_rate="
              f"{('%.3f' % fleet_match_rate) if fleet_match_rate is not None else 'n/a'} "
              f"autodemote={autodemote_summary} sla_action={sla_action} write_failures={write_failures}")
        if total == 0:
            print("WARN: l3_monitor loaded 0 seats — no role='live' is_enabled seats (no-op run)")
        # #1160: only a REAL fleet breach escalates the unmonitorable share to a SYSTEMIC alarm;
        # thin-volume evidence-starvation with a healthy fleet match rate is a NOTE, not an alarm.
        _unmon_line = l3_unmonitorable_alarm_line(
            unmonitorable, total, fleet_match_rate, cfg["fleet_sla"], deferred_excluded
        )
        if _unmon_line:
            print(_unmon_line)
        if write_failures:
            print(f"ALARM: l3_monitor — {write_failures} demote/audit/config write failure(s); "
                  "demotions may not have persisted")
            return 1
        return 0
    finally:
        db.close()


def run_historical_rescore(args, slippage_eta):
    """Read-only historical re-score/report mode for issue #960."""
    from src.database.connection import SyncSessionLocal

    args.dry_run = True
    args.historical_rescore = True
    report_path = _historical_report_path(args)
    results = []

    db = SyncSessionLocal()
    try:
        seats_raw = _load_historical_seats(db, args)
        total = len(seats_raw)
        print(f"HISTORICAL_RE_SCORE loaded {total} historical bench/live seat(s)")
        target_date = date.today()
        window_start_base = target_date - timedelta(days=args.match_staleness_days)
        seats = [
            _seat_to_dict(seat, db, window_start_base, target_date, args)
            for seat in seats_raw
        ]
    finally:
        db.close()

    if args.workers > 1 and seats:
        _prepare_for_fork(seats)
    results = compute_all_seat_verdicts(seats, args, slippage_eta, args.workers)
    row_records = [_historical_row_record(seat, result) for seat, result in zip(seats, results)]
    report = _write_historical_report(report_path, row_records)

    summary = report["summary"]
    print("HISTORICAL_RE_SCORE_SUMMARY")
    print(
        f"total={summary['total']} roles={summary['role_counts']} "
        f"statuses={summary['recomputed_status_counts']} "
        f"stale_status={summary['stale_status_count']} "
        f"retry_recommended={summary['retry_recommended_count']} "
        f"candidate_sufficient_rows={summary['candidate_sufficient_rows']} "
        f"report={report_path}"
    )
    for cand in [c for c in report["candidates"] if c["candidate_sufficient"]][:10]:
        print(
            "HISTORICAL_CANDIDATE "
            f"archetype_key={cand['archetype_key']} rows={cand['rows']} "
            f"matched={cand['matched']} regimes={cand['regimes']} roles={cand['roles']}"
        )
    for gap in report["gaps"][:10]:
        print(
            "HISTORICAL_EVIDENCE_GAP "
            f"key={gap['evidence_gap_key']} rows={gap['rows']} "
            f"matched={gap['matched']} roles={gap['roles']}"
        )
    return 0


def main(argv=None):
    args = _parse_args(argv)

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)

    from src.database.connection import SyncSessionLocal

    ev = _import_edge_validate()
    slippage_eta = ev._conservative_slippage_eta()

    print("execution_verify: per-seat execution-fidelity scorer")
    print(f"window_days={args.window_days} match_staleness_days={args.match_staleness_days} "
          f"min_matched={args.min_matched} "
          f"coverage_min={args.coverage_min} unmatched_live_rate_max={args.unmatched_live_rate_max} "
          f"band_ticks={args.band_ticks} min_regimes={args.min_regimes} "
          f"fidelity_fraction={getattr(args, 'fidelity_fraction', DEFAULT_FIDELITY_FRACTION)} "
          f"min_live_pnl={getattr(args, 'min_live_pnl', DEFAULT_MIN_LIVE_PNL)} "
          f"max_fill_delta_ticks={getattr(args, 'max_fill_delta_ticks', DEFAULT_MAX_FILL_DELTA_TICKS)} "
          f"fill_delta_median_min_matched={getattr(args, 'fill_delta_median_min_matched', DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED)} "
          f"cross_seat_fills={getattr(args, 'cross_seat_fills', False)} dry_run={args.dry_run}")

    if getattr(args, "historical_rescore", False):
        return run_historical_rescore(args, slippage_eta)

    results = []
    commit_failures = 0
    # Own the session explicitly instead of get_db(). get_db() commits on normal context
    # exit (connection.py), which would (a) re-introduce an implicit batch commit on top of
    # the per-seat commits and (b) raise OUT of the `with` block if connectivity drops at
    # context exit — reporting the whole run FAILED even though every per-seat verdict is
    # already durable. This scorer manages its own commit boundaries so a `timeout 3600`
    # SIGTERM (or crash) mid-loop keeps the verdicts already committed. See issue #512.
    db = SyncSessionLocal()
    try:
        # #725: in the default (bench) cohort, apply the fleet-SLA L2-gate tightening
        # multiplier read from ft_pipeline_config. DEFAULT 1.0 => byte-identical to today.
        # This is the consumer side of run_l3_monitor's fleet-SLA brake. Skipped for
        # --live-monitor (the monitor scores breaches at the standard threshold). Read
        # here under the already-open session; any error leaves t1_rate untouched (no-op).
        if not getattr(args, "live_monitor", False):
            from sqlalchemy import text
            try:
                _mult_row = db.execute(text(
                    "SELECT l2_gate_tighten_multiplier FROM ft_pipeline_config WHERE id = TRUE"
                )).fetchone()
                _mult = float(_mult_row[0]) if _mult_row and _mult_row[0] is not None else 1.0
                if _mult and abs(_mult - 1.0) > 1e-9:
                    _tightened = min(0.999, args.t1_rate * _mult)
                    print(f"#725 L2 gate tightened by fleet-SLA multiplier {_mult}: "
                          f"t1_rate {args.t1_rate} -> {_tightened:.4f}")
                    args.t1_rate = _tightened
            except Exception as _exc:
                # Roll back so the SELECT's failed-transaction state does not poison the
                # subsequent _load_seats query ("current transaction is aborted"). The
                # multiplier column may be absent until the #725 migration is applied — a
                # benign, default-1.0 (no-op) case that must NOT break bench-mode scoring.
                try:
                    db.rollback()
                except Exception:
                    pass
                print(f"WARN: #725 L2-gate multiplier read failed ({_exc}) — using default t1_rate")
        seats_raw = _load_seats(db, args)
        total = len(seats_raw)
        print(f"loaded {total} seat(s)")
        target_date = date.today()
        window_start_base = target_date - timedelta(days=args.match_staleness_days)
        seats = [
            _seat_to_dict(seat, db, window_start_base, target_date, args)
            for seat in seats_raw
        ]
    finally:
        db.close()

    executor = None
    if args.workers > 1 and seats:
        # READ is complete and the owned session is closed. Dispose + preload before fork so
        # workers inherit only clean DB state and the shared bar cache.
        _prepare_for_fork(seats)
        eff = max(1, min(args.workers, os.cpu_count() or 1))
        mp_ctx = multiprocessing.get_context(_MP_START_METHOD)
        import gc
        gc.freeze()
        executor = ProcessPoolExecutor(max_workers=eff, mp_context=mp_ctx)

    try:
        for offset in range(0, len(seats), args.chunk_size):
            chunk = seats[offset: offset + args.chunk_size]
            if executor is None:
                chunk_results = compute_all_seat_verdicts(chunk, args, slippage_eta, 1)
            else:
                broke: list = []
                chunk_results = _compute_all_seat_verdicts_with_executor(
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

            # Compute is complete before this chunk's fresh persist session opens (#533).
            # Per-seat commits inside the chunk preserve prior verdicts on timeout/crash.
            persist_db = SyncSessionLocal()
            try:
                for result in chunk_results:
                    results.append(result)
                    # #725: in --live-monitor mode we do NOT write the bench execution_status
                    # path — the L3 decision pass (run_l3_monitor, below) owns all mutation of
                    # live seats (demote via the locked SQL fn). Just collect + print here.
                    if not args.dry_run and not getattr(args, "live_monitor", False):
                        try:
                            persist_seat_result(persist_db, result, args)
                            persist_db.commit()
                            result["committed"] = True
                        except Exception as exc:
                            # A persist/commit failure means THIS seat's verdict did NOT persist.
                            # Roll back so the session is usable for the next seat, mark + count
                            # it, and escalate below — a SWALLOWED failure must never let the run
                            # report healthy while persisting nothing on a real-money promotion gate.
                            persist_db.rollback()
                            commit_failures += 1
                            result["committed"] = False
                            print(
                                f"⚠ execution_verify: per-seat commit failed for seat {result['id']} "
                                f"— rolled back, verdict NOT persisted, seat resumes next run: {exc}"
                            )
                    print(
                        f"seat {result['id']}: {result['status']} "
                        f"matched={result['matched']} t0={result['t0']} t1={result['t1']} "
                        f"t2={result['t2']} unmatched_bt={result.get('unmatched_bt', 0)} "
                        f"unmatched_live={result.get('unmatched_live', 0)} "
                        f"unscorable={result.get('matched_unscorable', 0)} "
                        f"coverage={result.get('coverage', 0.0):.3f} "
                        f"off_session_bt_dropped={result.get('off_session_bt_dropped', 0)} "
                        f"live_pnl={result.get('live_pnl')} bt_pnl={result.get('bt_pnl')} "
                        f"pnl_gap={result.get('pnl_gap')} "
                        # #1166: adjusted|raw fill-delta medians per leg so every fleet run
                        # exposes what the lag/anchor model changed, breach or not.
                        f"fill_delta_entry={result.get('median_entry_fill_delta_ticks')}"
                        f"|raw={result.get('median_entry_fill_delta_ticks_raw')} "
                        f"fill_delta_exit={result.get('median_exit_fill_delta_ticks')}"
                        f"|raw={result.get('median_exit_fill_delta_ticks_raw')} "
                        f"|anchored={result.get('median_exit_fill_delta_ticks_adj')} "
                        f"p95_entry={result.get('entry_fill_delta_p95_ticks')}"
                        f"|raw={result.get('entry_fill_delta_p95_ticks_raw')}"
                        # #1523 (decision 2): the centre-relative tail on the fleet line. Without
                        # it, "is this tail just the centre?" needs a re-score to answer; with it,
                        # one nightly log read settles it for every seat at once.
                        f"|centered={result.get('entry_fill_delta_p95_centered_ticks')} "
                        f"p95_exit={result.get('exit_fill_delta_p95_ticks')}"
                        f"|raw={result.get('exit_fill_delta_p95_ticks_raw')}"
                        f"|anchored={result.get('exit_fill_delta_p95_ticks_adj')}"
                        f"|centered={result.get('exit_fill_delta_p95_centered_ticks')} "
                        f"tail_centered={result.get('fill_delta_tail_centered')} "
                        f"exit_adj_sel={result.get('n_exit_adj_selected')} "
                        f"scored_pairs={result.get('n_scored_pairs')} "
                        f"exit_model={result.get('exit_model_selected')} "
                        f"(b{result.get('n_exit_bracket')}/f{result.get('n_exit_flatten')}"
                        f"/u{result.get('n_exit_unresolved')}) "
                        # #1248: flips on the fleet line. Without these a p95 that MOVED between
                        # the two nightly paths is un-attributable from the fleet output alone —
                        # which is the whole point of landing the exclusion behind a flag.
                        f"flips={result.get('bracket_flip_count')}"
                        f"/{result.get('bracket_flip_candidate_pairs')}"
                        f"|tp_sl={result.get('bracket_flip_bt_tp_live_sl')}"
                        f"/sl_tp={result.get('bracket_flip_bt_sl_live_tp')}"
                        f"|unclass={result.get('bracket_flip_unclassifiable_pairs')}"
                        f"|excl={result.get('bracket_flip_excluded')} "
                        # #1523: the wider divergence class on the same fleet line, so a nightly
                        # log read shows flips and divergence side by side.
                        f"divergent={result.get('bracket_divergent_count')}"
                        f"|live_leg={result.get('bracket_divergent_live_leg_only')}"
                        # Distinct key from the flip summary's `excl=` above — two tokens named
                        # `excl=` on one line would make a log grep ambiguous about which lever
                        # it just read.
                        f"|div_excl={result.get('bracket_divergence_excluded')} "
                        f"regimes={result['regimes']} reason={result['reason']}"
                    )
            finally:
                persist_db.close()
    finally:
        if executor is not None:
            executor.shutdown()

    # #725 AC-7: L3 post-promotion fidelity monitor decision pass owns its own SUMMARY,
    # mutation (flag-gated auto-demote), and exit code. Branch BEFORE the bench SUMMARY.
    if getattr(args, "live_monitor", False):
        return run_l3_monitor(results, args)

    total = len(results)
    # Count only verdicts that actually COMMITTED. A non-dry-run seat whose commit failed did
    # not persist, so it must not inflate the verified/funnel counts (Forge CRITICAL). Dry-run
    # seats carry no 'committed' key and default True — the dry-run SUMMARY is informational.
    def _committed(r):
        return r.get("committed", True)

    verified = sum(1 for r in results if r["status"] == "execution_verified" and _committed(r))
    failed = sum(1 for r in results if r["status"] == "exec_failed" and _committed(r))
    quarantined = sum(1 for r in results if r["status"] == "quarantined" and _committed(r))
    verifying = sum(1 for r in results if r["status"] == "verifying" and _committed(r))
    error_defers = sum(1 for r in results if r.get("is_error_defer"))

    # #590: aggregate the live-session filter's effect so a fleet-wide silent no-op is visible.
    off_session_total = sum(int(r.get("off_session_bt_dropped", 0)) for r in results)
    # Seats that actually ran the backtest carry the session_filter_resolved key (early defers
    # — no live fills, backtest error — do not). Among those, how many resolved a session?
    filter_seats = [r for r in results if "session_filter_resolved" in r]
    resolved_seats = sum(1 for r in filter_seats if r.get("session_filter_resolved"))

    print("SUMMARY")
    print(f"total={total} verified={verified} exec_failed={failed} quarantined={quarantined} verifying={verifying} error_defers={error_defers} commit_failures={commit_failures} off_session_bt_dropped_total={off_session_total} session_filter_resolved_seats={resolved_seats}/{len(filter_seats)}")
    # #590 dead-gate guard (silent-failure review HIGH): if the filter is ENABLED but resolved on
    # 0 of the seats that ran a backtest, it has silently reverted to pre-#590 (e.g. src.live.session
    # import regression / dropped session columns) while the run still reads healthy. Surface it.
    if not getattr(args, "no_session_filter", False) and filter_seats and resolved_seats == 0:
        print("WARN: #590 session filter ENABLED but resolved on 0 of "
              f"{len(filter_seats)} backtested seat(s) — filter is a silent no-op "
              "(check src.live.session import / live_strategies session columns); unmatched_bt reverted to pre-#590")
    elif not getattr(args, "no_session_filter", False) and resolved_seats >= 3 and off_session_total == 0:
        print(f"WARN: #590 session filter resolved on {resolved_seats} seat(s) but dropped 0 "
              "off-session backtest entries fleet-wide — unexpected for RTH-gated seats "
              "(entry-time classification may be failing)")
    # A zero-seat run is a silent no-op without this WARN: the cohort is now tightly
    # scoped to enabled role='bench' pending/verifying seats, so an empty result (no
    # candidates, or a mis-scoped/mis-cased cohort) would otherwise complete "healthy"
    # with no signal in the #497 cron funnel. Surface it distinctly so the funnel shows it.
    if total == 0:
        print("WARN: execution_verify loaded 0 seats — no enabled role='bench' pending/verifying candidates (no-op run; verify cohort if unexpected)")
    if total and (error_defers / total) > ERROR_DEFER_ALARM_FRACTION:
        print(f"ALARM: systemic execution verification error-defer fraction {error_defers / total:.3f} exceeds {ERROR_DEFER_ALARM_FRACTION:.3f}")
    # Any per-seat commit failure is a systemic signal: those verdicts were NOT persisted, so
    # the run must NOT read as a healthy ✅ COMPLETED. Emit the canonical ALARM token the cron
    # wrapper greps ('ALARM: systemic execution verification') AND return non-zero so the
    # wrapper's EXIT_CODE path reports FAILED. See issue #512 + the silent-failure review.
    if commit_failures:
        print(f"ALARM: systemic execution verification commit failures: {commit_failures}/{total} seat commit(s) failed — those verdicts were NOT persisted")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
