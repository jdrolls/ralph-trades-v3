#!/usr/bin/env python3
"""Exact fidelity-pair classifier: BRACKET_FLIP / FRAME_OFFSET / MIS_PAIRED / GENUINE_SLIPPAGE / UNCLASSIFIED (#1255, #1285).

Child 2a of #1246 (epic #1244). This module is **pure**: it performs no I/O of any
kind — no filesystem, no network, no database, no logging, no environment reads. It
imports only `math` and `dataclasses` from the standard library. Everything it needs
arrives as arguments; everything it knows leaves as a return value.

Why it exists
-------------
The execution-fidelity fill-delta gate treats every backtest-vs-live price divergence
as *slippage*. It isn't. Four mechanically distinct things produce a price delta:

* **BRACKET_FLIP** — the backtest hit one bracket leg and live hit the *other*. The
  price delta is then ``tp_ticks + sl_ticks`` wide *by construction*, no matter how
  perfect the fills were. Seat 588 (ES, sl=31/tp=32) flips at 63 ticks — which breaches
  a 32-tick tail threshold on **every** flip, entirely independent of fill quality.
* **FRAME_OFFSET** — both legs are shifted by the *same* price offset (a contract-month
  or market-frame difference) that the session basis does not explain. The trade's own
  internal move is identical; only the frame moved.
* **MIS_PAIRED** — a bracketed trade's internal move lives in ``[-sl_ticks,
  +tp_ticks]``, so the widest same-trade divergence is the bracket span
  (``sl_ticks + tp_ticks``). That edge is ``BRACKET_FLIP``, already resolved above;
  a larger divergence is a pairing artifact. A flat tick bound was rejected because
  corpus tick sizes range 0.1 to 1.0, making one fixed count a 10x different dollar
  bound across instruments (#1285).
* **GENUINE_SLIPPAGE** — what is actually left: a well-formed pair that is neither of
  the above.

`UNCLASSIFIED` is a real, first-class return value, never a fallback dressed as one:
ill-formed or missing inputs are *emitted as unclassified*, because the eventual size
of that population is itself a finding. Coercing it into `GENUINE_SLIPPAGE` would
silently inflate the very bucket the gate scores.

Scope
-----
Classifiers ONLY. No CLI, no corpus generation, no `fidelity_evaluator_calibrations`
writes, no per-seat reporting — those are #1256 (2b), #1257 (2c), #1258 (2d). This
module is the correctness oracle they consume.

Guardrail (carried from #1246)
------------------------------
Judge every gate change by false-positive / false-negative rate against the labeled
set, never by how many seats graduated. A change that graduates seats without moving
FP/FN is a threshold weakening wearing a bug fix's clothes.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "BRACKET_FLIP",
    "FRAME_OFFSET",
    "MIS_PAIRED",
    "GENUINE_SLIPPAGE",
    "UNCLASSIFIED",
    "LABELS",
    "LEG_TP",
    "LEG_SL",
    "LEG_OTHER",
    "DEFAULT_LEG_TOLERANCE_TICKS",
    "DEFAULT_BAND_TICKS",
    "DEFAULT_MIS_PAIRING_DIVERGENCE_MULT",
    "Classification",
    "classify_pair",
    "is_bracket_flip",
    "is_frame_offset",
    "is_mis_paired",
    "is_genuine_slippage",
    "is_unclassified",
    "is_well_formed",
    "move_ticks",
    "normalize_direction",
    "resolve_leg",
]

BRACKET_FLIP = "BRACKET_FLIP"
FRAME_OFFSET = "FRAME_OFFSET"
MIS_PAIRED = "MIS_PAIRED"
GENUINE_SLIPPAGE = "GENUINE_SLIPPAGE"
UNCLASSIFIED = "UNCLASSIFIED"

#: Every label this module can emit. Consumers should treat this as the closed set.
LABELS = (BRACKET_FLIP, FRAME_OFFSET, MIS_PAIRED, GENUINE_SLIPPAGE, UNCLASSIFIED)

LEG_TP = "TP"
LEG_SL = "SL"
LEG_OTHER = "OTHER"

#: Bracket legs that count as *resolved* — only these can participate in a flip.
_RESOLVED_LEGS = frozenset({LEG_TP, LEG_SL})

#: +/-2 ticks throughout, to absorb fill rounding (#1255). A tighter tolerance would
#: reject exact-bracket fills that landed one tick off the modeled price; a looser one
#: would start swallowing genuine divergence into the bracket legs.
DEFAULT_LEG_TOLERANCE_TICKS = 2.0

#: Mirrors `execution_verify.DEFAULT_BAND_TICKS` — the faithful-fill tick band. Used
#: only by the FRAME_OFFSET basis clause: an entry offset inside the band is ordinary
#: copy-execution noise, not a frame shift.
DEFAULT_BAND_TICKS = 8.0

#: Multiplier on the bracket span (sl_ticks + tp_ticks) above which a pair's internal-move
#: divergence is read as a pairing artifact rather than fill divergence (#1285). A free
#: parameter so #1257's calibration sweep can move it; 1.0 is the geometric bound itself.
DEFAULT_MIS_PAIRING_DIVERGENCE_MULT = 1.0

# Reasons attached to an UNCLASSIFIED result, so the population can be triaged rather
# than merely counted.
_REASON_OK = "well_formed"
_REASON_BAD_GEOMETRY = "invalid_geometry"
_REASON_BAD_DIRECTION = "invalid_direction"
_REASON_BAD_PRICES = "missing_or_nonfinite_prices"
_REASON_BAD_TOLERANCE = "invalid_tolerance"
_REASON_BAD_MIS_PAIRING_MULT = "invalid_mis_pairing_mult"


def _finite(value: Any) -> bool:
    """True iff `value` is a real, finite number. Booleans are NOT numbers here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def normalize_direction(direction: Any) -> float | None:
    """Normalize a trade direction to ``+1.0`` (long) / ``-1.0`` (short), else ``None``.

    Accepts the numeric form the classifier signature specifies (``bt_dir``) and the
    short string form the scorer's pair dumps carry (``dir=L`` / ``dir=S``), so callers
    do not each re-implement the same coercion. A zero, a NaN, or an unknown token is
    ``None`` — an ill-formed direction, not a silent default to long.
    """
    if isinstance(direction, str):
        token = direction.strip().upper()
        if token in ("L", "LONG", "BUY", "B", "+1"):
            return 1.0
        if token in ("S", "SHORT", "SELL", "-1"):
            return -1.0
        return None
    if not _finite(direction):
        return None
    value = float(direction)
    if value > 0:
        return 1.0
    if value < 0:
        return -1.0
    return None


def move_ticks(entry: float, exit_price: float, direction: float, tick_size: float) -> float:
    """Signed, direction-adjusted move in ticks: ``(exit - entry) * dir / tick_size``.

    Positive means the trade moved in its favor, so a take-profit reads ``+tp_ticks``
    and a stop reads ``-sl_ticks`` for a long and a short alike.
    """
    return (float(exit_price) - float(entry)) * float(direction) / float(tick_size)


def resolve_leg(
    move: float,
    sl_ticks: float,
    tp_ticks: float,
    tolerance_ticks: float = DEFAULT_LEG_TOLERANCE_TICKS,
) -> str:
    """Resolve a signed tick move to the bracket leg it landed on.

    Returns ``TP`` / ``SL`` / ``OTHER``. TP is checked first: when a degenerate bracket
    has ``tp_ticks == -sl_ticks`` the two windows coincide and the profit leg wins.
    """
    if abs(float(move) - float(tp_ticks)) <= float(tolerance_ticks):
        return LEG_TP
    if abs(float(move) + float(sl_ticks)) <= float(tolerance_ticks):
        return LEG_SL
    return LEG_OTHER


def is_well_formed(
    bt_e: Any,
    bt_x: Any,
    lv_e: Any,
    lv_x: Any,
    bt_dir: Any,
    tick_size: Any,
    sl_ticks: Any,
    tp_ticks: Any,
    basis: Any,
    band_ticks: Any,
    leg_tolerance_ticks: Any = DEFAULT_LEG_TOLERANCE_TICKS,
    mis_pairing_divergence_mult: Any = DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
) -> bool:
    """True iff every input is present, finite, and inside its admissible range.

    The inverse of :func:`is_unclassified` — a pair that fails this can carry no label
    other than ``UNCLASSIFIED``.
    """
    return _wellformed_reason(
        bt_e, bt_x, lv_e, lv_x, bt_dir, tick_size, sl_ticks, tp_ticks,
        basis, band_ticks, leg_tolerance_ticks, mis_pairing_divergence_mult,
    ) == _REASON_OK


def _wellformed_reason(
    bt_e: Any, bt_x: Any, lv_e: Any, lv_x: Any, bt_dir: Any, tick_size: Any,
    sl_ticks: Any, tp_ticks: Any, basis: Any, band_ticks: Any, leg_tolerance_ticks: Any,
    mis_pairing_divergence_mult: Any = DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
) -> str:
    """Return ``_REASON_OK`` or the specific reason the pair is ill-formed."""
    if not all(_finite(value) for value in (bt_e, bt_x, lv_e, lv_x, basis)):
        return _REASON_BAD_PRICES
    # Bracket geometry comes from `winners.parameters`; a non-positive tick size or
    # bracket width is not a small bracket, it is a broken row.
    if not all(_finite(value) and float(value) > 0 for value in (tick_size, sl_ticks, tp_ticks)):
        return _REASON_BAD_GEOMETRY
    if not _finite(band_ticks) or float(band_ticks) < 0:
        return _REASON_BAD_GEOMETRY
    if not _finite(leg_tolerance_ticks) or float(leg_tolerance_ticks) < 0:
        return _REASON_BAD_TOLERANCE
    if not _finite(mis_pairing_divergence_mult) or float(mis_pairing_divergence_mult) < 0:
        return _REASON_BAD_MIS_PAIRING_MULT
    if normalize_direction(bt_dir) is None:
        return _REASON_BAD_DIRECTION
    return _REASON_OK


def is_unclassified(
    bt_e: Any,
    bt_x: Any,
    lv_e: Any,
    lv_x: Any,
    bt_dir: Any,
    tick_size: Any,
    sl_ticks: Any,
    tp_ticks: Any,
    basis: Any,
    band_ticks: Any,
    leg_tolerance_ticks: Any = DEFAULT_LEG_TOLERANCE_TICKS,
    mis_pairing_divergence_mult: Any = DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
) -> bool:
    """True iff the inputs are missing or ill-formed, so no label can be earned.

    ``UNCLASSIFIED`` is emitted, never forced into another bucket: the size of this
    population is itself a finding about pair-matching quality.
    """
    return not is_well_formed(
        bt_e, bt_x, lv_e, lv_x, bt_dir, tick_size, sl_ticks, tp_ticks,
        basis, band_ticks, leg_tolerance_ticks, mis_pairing_divergence_mult,
    )


def is_bracket_flip(bt_leg: str, live_leg: str) -> bool:
    """``bt_leg != live_leg`` and both legs resolved to a bracket end.

    One side hitting ``OTHER`` is not a flip — the trade did not resolve on the
    opposite bracket leg, it simply exited somewhere else.
    """
    return bt_leg != live_leg and bt_leg in _RESOLVED_LEGS and live_leg in _RESOLVED_LEGS


def is_frame_offset(
    bt_e: float,
    bt_x: float,
    lv_e: float,
    lv_x: float,
    bt_move: float,
    live_move: float,
    tick_size: float,
    basis: float,
    band_ticks: float = DEFAULT_BAND_TICKS,
    leg_tolerance_ticks: float = DEFAULT_LEG_TOLERANCE_TICKS,
) -> bool:
    """Both legs shifted by the same price offset, with an internal move that matches.

    Three clauses, all required:

    1. ``|(lv_e - bt_e) - (lv_x - bt_x)| <= tolerance ticks`` — entry and exit moved by
       the *same* amount, i.e. the whole trade was translated, not distorted.
    2. ``|bt_move_ticks - live_move_ticks| <= tolerance`` — the trade's own internal
       move is unchanged, which is the same statement measured from inside the trade.
    3. ``|lv_e - bt_e - basis| > band_ticks * tick_size`` — the shift survives the
       session basis. An offset the basis already explains is ordinary market-frame
       noise the scorer corrects for; only a *residual* shift is a frame offset.

    Note on clauses 1 and 2 (#1255): they are **algebraically identical**, not two
    independent filters. Expanding clause 1 in ticks::

        [(lv_e - bt_e) - (lv_x - bt_x)] / tick == -dir * (live_move - bt_move)

    and ``|dir| == 1``, so ``|clause 1| == |clause 2|`` for every input — verified over
    200k randomized pairs with zero counterexamples, and pinned by
    ``test_frame_offset_clauses_one_and_two_are_algebraically_identical``. Both are kept
    because #1246/#1255 specify both and consumers read the predicate against that spec;
    neither adds discrimination the other lacks. That matters for calibration: clause 1
    and clause 2 cannot be tuned independently, so the FRAME_OFFSET population is
    governed by exactly two free parameters (``leg_tolerance_ticks``, ``band_ticks``),
    not three.
    """
    tolerance_price = float(leg_tolerance_ticks) * float(tick_size)
    entry_offset = float(lv_e) - float(bt_e)
    exit_offset = float(lv_x) - float(bt_x)
    return (
        abs(entry_offset - exit_offset) <= tolerance_price
        and abs(float(bt_move) - float(live_move)) <= float(leg_tolerance_ticks)
        and abs(entry_offset - float(basis)) > float(band_ticks) * float(tick_size)
    )


def is_mis_paired(
    bt_move: float,
    live_move: float,
    sl_ticks: float,
    tp_ticks: float,
    mis_pairing_divergence_mult: float = DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
) -> bool:
    """True iff internal-move divergence exceeds the bracket's geometric span.

    A bracketed trade's internal move lives in ``[-sl_ticks, +tp_ticks]``, so the
    widest divergence two same-trade sides can show is ``sl_ticks + tp_ticks``. That
    maximal case is exactly ``BRACKET_FLIP``, resolved at higher precedence. Beyond
    the span, at least one side ran outside its own bracket, indicting the pairing
    rather than fill quality. A flat tick bound was rejected: corpus tick sizes range
    from 0.1 to 1.0, so one fixed tick count creates a 10x different dollar bound
    across instruments (#1285).
    """
    return abs(float(bt_move) - float(live_move)) > float(mis_pairing_divergence_mult) * (
        float(sl_ticks) + float(tp_ticks)
    )


def is_genuine_slippage(
    bt_e: Any,
    bt_x: Any,
    lv_e: Any,
    lv_x: Any,
    bt_dir: Any,
    tick_size: Any,
    sl_ticks: Any,
    tp_ticks: Any,
    basis: Any,
    band_ticks: Any = DEFAULT_BAND_TICKS,
    leg_tolerance_ticks: Any = DEFAULT_LEG_TOLERANCE_TICKS,
    mis_pairing_divergence_mult: Any = DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
) -> bool:
    """Well-formed, and neither a flip, a frame offset, nor a mis-pairing — real fill divergence."""
    return classify_pair(
        bt_e, bt_x, lv_e, lv_x, bt_dir, tick_size, sl_ticks, tp_ticks,
        basis, band_ticks, leg_tolerance_ticks, mis_pairing_divergence_mult,
    ).label == GENUINE_SLIPPAGE


@dataclass(frozen=True)
class Classification:
    """The label plus every intermediate a consumer would otherwise recompute.

    Frozen, so a downstream aggregation cannot mutate a pair's verdict in place.
    Diagnostic fields are ``None`` when the pair was ill-formed and no arithmetic ran.
    """

    label: str
    reason: str
    bt_leg: str | None = None
    live_leg: str | None = None
    bt_move_ticks: float | None = None
    live_move_ticks: float | None = None
    entry_delta_ticks: float | None = None
    exit_delta_ticks: float | None = None
    internal_move_divergence_ticks: float | None = None
    basis_residual_ticks: float | None = None
    mis_pairing_bound_ticks: float | None = None
    mis_pairing_divergence_mult: float = DEFAULT_MIS_PAIRING_DIVERGENCE_MULT
    tolerance_ticks: float = DEFAULT_LEG_TOLERANCE_TICKS
    band_ticks: float = DEFAULT_BAND_TICKS
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe mapping, for corpus rows written by #1256 (2b)."""
        return {
            "label": self.label,
            "reason": self.reason,
            "bt_leg": self.bt_leg,
            "live_leg": self.live_leg,
            "bt_move_ticks": self.bt_move_ticks,
            "live_move_ticks": self.live_move_ticks,
            "entry_delta_ticks": self.entry_delta_ticks,
            "exit_delta_ticks": self.exit_delta_ticks,
            "internal_move_divergence_ticks": self.internal_move_divergence_ticks,
            "basis_residual_ticks": self.basis_residual_ticks,
            "mis_pairing_bound_ticks": self.mis_pairing_bound_ticks,
            "mis_pairing_divergence_mult": self.mis_pairing_divergence_mult,
            "tolerance_ticks": self.tolerance_ticks,
            "band_ticks": self.band_ticks,
            **self.diagnostics,
        }


def classify_pair(
    bt_e: Any,
    bt_x: Any,
    lv_e: Any,
    lv_x: Any,
    bt_dir: Any,
    tick_size: Any,
    sl_ticks: Any,
    tp_ticks: Any,
    basis: Any,
    band_ticks: Any = DEFAULT_BAND_TICKS,
    leg_tolerance_ticks: Any = DEFAULT_LEG_TOLERANCE_TICKS,
    mis_pairing_divergence_mult: Any = DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
) -> Classification:
    """Classify one backtest/live pair into exactly one of :data:`LABELS`.

    Precedence is fixed and total — ill-formed first, then flip, then frame offset,
    then mis-pairing, then whatever remains:

    1. ``UNCLASSIFIED`` — inputs missing or ill-formed.
    2. ``BRACKET_FLIP`` — the legs disagree and both resolved.
    3. ``FRAME_OFFSET`` — both legs translated by the same basis-surviving offset.
    4. ``MIS_PAIRED`` — internal moves diverge beyond the bracket span.
    5. ``GENUINE_SLIPPAGE`` — well-formed and none of the above.

    ``BRACKET_FLIP`` outranks ``MIS_PAIRED`` because a flip's divergence is
    ``tp_ticks + sl_ticks`` by construction and is a real same-trade mechanism.
    ``FRAME_OFFSET`` can never be mis-paired because its clause 2 already bounds the
    internal-move divergence by ``leg_tolerance_ticks``. ``BRACKET_FLIP`` also
    outranks ``FRAME_OFFSET`` because a flip's exit offset is ``tp_ticks + sl_ticks``
    wide while its entry offset is small, so clause 1 of the frame-offset test cannot
    hold for any non-degenerate bracket.
    """
    reason = _wellformed_reason(
        bt_e, bt_x, lv_e, lv_x, bt_dir, tick_size, sl_ticks, tp_ticks,
        basis, band_ticks, leg_tolerance_ticks, mis_pairing_divergence_mult,
    )
    if reason != _REASON_OK:
        return Classification(label=UNCLASSIFIED, reason=reason)

    direction = normalize_direction(bt_dir)
    assert direction is not None  # guaranteed by _wellformed_reason above
    tick = float(tick_size)
    tolerance = float(leg_tolerance_ticks)
    band = float(band_ticks)
    mult = float(mis_pairing_divergence_mult)
    sl = float(sl_ticks)
    tp = float(tp_ticks)
    bound = mult * (sl + tp)

    bt_move = move_ticks(bt_e, bt_x, direction, tick)
    live_move = move_ticks(lv_e, lv_x, direction, tick)
    bt_leg = resolve_leg(bt_move, sl, tp, tolerance)
    live_leg = resolve_leg(live_move, sl, tp, tolerance)

    entry_delta_ticks = (float(lv_e) - float(bt_e)) / tick
    exit_delta_ticks = (float(lv_x) - float(bt_x)) / tick
    basis_residual_ticks = (float(lv_e) - float(bt_e) - float(basis)) / tick

    common = {
        "bt_leg": bt_leg,
        "live_leg": live_leg,
        "bt_move_ticks": bt_move,
        "live_move_ticks": live_move,
        "entry_delta_ticks": entry_delta_ticks,
        "exit_delta_ticks": exit_delta_ticks,
        "internal_move_divergence_ticks": abs(bt_move - live_move),
        "basis_residual_ticks": basis_residual_ticks,
        "mis_pairing_bound_ticks": bound,
        "mis_pairing_divergence_mult": mult,
        "tolerance_ticks": tolerance,
        "band_ticks": band,
    }

    if is_bracket_flip(bt_leg, live_leg):
        return Classification(
            label=BRACKET_FLIP,
            reason="bracket_flip",
            diagnostics={"expected_flip_width_ticks": tp + sl},
            **common,
        )

    if is_frame_offset(
        bt_e, bt_x, lv_e, lv_x, bt_move, live_move, tick, basis, band, tolerance,
    ):
        # Distinguish a whole-contract frame shift from a residual the basis
        # under-corrected; 2b reports these separately.
        source = (
            "contract_frame"
            if abs(float(lv_e) - float(bt_e)) > band * tick
            else "session_basis"
        )
        return Classification(
            label=FRAME_OFFSET,
            reason="frame_offset",
            diagnostics={"frame_offset_source": source},
            **common,
        )

    if is_mis_paired(bt_move, live_move, sl, tp, mult):
        return Classification(
            label=MIS_PAIRED,
            reason="internal_move_divergence_exceeds_bracket_span",
            diagnostics={"bracket_span_ticks": sl + tp},
            **common,
        )

    return Classification(label=GENUINE_SLIPPAGE, reason="not_flip_not_frame", **common)
