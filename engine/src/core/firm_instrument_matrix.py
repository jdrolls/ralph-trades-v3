"""
Per-Firm Tradable Instrument Matrix — canonical source of truth (issue #698)

WHY THIS EXISTS
---------------
A strategy can be technically valid yet *useless* for a firm/account if the
instrument is not tradable / payable there. Bench selection, archetype-coverage
campaigns, and L2->L3 promotion (epic #695) must hard-exclude instruments the
target firm won't pay out on — otherwise scarce verification capacity is burned
on payout-risk landmines.

This module is the queryable source of truth for **which instruments each prop
firm can trade / pay out on**. It is consumed by future #695 work (promotion
diversity hard-excludes, archetype-coverage candidate selection) and rendered
into docs/prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md.

DESIGN — respects the #440 doctrine
-----------------------------------
`engine/src/core/apex.py:1498` deliberately removed the hardcoded
`APEX_V4_SUSPENDED` set: global instrument availability is DB-driven via
`instruments.active`, NOT a static constant that silently rots. This module
honors that — it does NOT reintroduce a hardcoded global ban set:

  * GLOBAL backbone  = a dated SNAPSHOT of `instruments.active` (the authority).
    A globally-inactive instrument is DISALLOWED for every firm (the engine
    produces no winners for it, so no firm can trade it).
  * PER-FIRM layer   = overrides ONLY where we have evidence — ALLOWED from
    live-fill ground truth, DISALLOWED from a documented firm product ban, or a
    documented CAVEAT. Everything else resolves to UNKNOWN (needs operator
    verification), which is an HONEST state, not a guess.

A per-firm DISALLOWED cell is the case `instruments.active` cannot express: the
instrument is globally tradable and legal on other firms, but THIS firm will not
trade it. Those cells are materialized into the `firm_instrument_policy` table
(migrate_2026-07-29_firm_instrument_policy.sql) so the SQL enforcement path —
promotion_cap_block_reason(), bench enrollment — sees the same bans this module
does. `per_firm_disallowed_cells()` is the seed contract; a drift test pins it.

Provenance + an as-of date accompany every non-UNKNOWN assertion. When a firm
changes its tradable set, update FIRM_OVERRIDES here (and re-render the doc) —
see the doc's "How to update" section.

GROUND TRUTH BASIS (as of 2026-06-20, dora prod)
------------------------------------------------
  * GLOBAL_ACTIVE / INSTRUMENT_FAMILY: snapshot of the `instruments` table.
    All metals (GC, HG, MGC, PL, SI) are active=t — the long-standing
    "Apex metals suspended" claim in AGENTS.md was stale.
  * Live-fill ALLOWED evidence: `live_strategies` rows with role='live'
    JOINed to winners.instrument_id and prop_farm_accounts.firm.
"""

from __future__ import annotations

import re
from typing import Iterable, NamedTuple, Optional

# ==============================================================================
# Availability states (issue #698 acceptance criterion: distinguish at least
# allowed / disallowed / unknown-needs-verification / caveat)
# ==============================================================================
ALLOWED = "allowed"            # tradable AND payable on this firm
DISALLOWED = "disallowed"      # firm will not trade / pay out on this instrument
UNKNOWN = "unknown"            # not yet verified for this firm — needs operator check
CAVEAT = "caveat"              # tradable WITH a firm-specific restriction (see provenance)

ALL_STATES = (ALLOWED, DISALLOWED, UNKNOWN, CAVEAT)

# Date the GLOBAL_ACTIVE snapshot + live-fill evidence below were captured from
# dora prod. Bump when re-snapshotting.
AS_OF = "2026-06-20"

# ==============================================================================
# Canonical firm roster — the firms Ralph supports or plans to support.
# Source: engine/src/core/firm_configs.py firm_name= values.
# ==============================================================================
FIRMS: tuple[str, ...] = (
    "apex",
    "tradeify",
    "bulenox",
    "mffu",
    "lucid",
    "goat",
    "blueguardian",
    "blusky",
    "tradeday",
)

# ==============================================================================
# GLOBAL backbone — snapshot of the `instruments` table (the #440 authority).
# active=False here => DISALLOWED for EVERY firm (engine produces no winners).
# Re-snapshot with: SELECT symbol, family, active FROM instruments;
# ==============================================================================
# symbol -> (family, active)
_INSTRUMENTS_SNAPSHOT: dict[str, tuple[str, bool]] = {
    # agriculture
    "ZC": ("agriculture", True),
    "ZS": ("agriculture", True),
    "ZL": ("agriculture", False),
    "ZM": ("agriculture", False),
    "ZW": ("agriculture", False),
    # currencies
    "6A": ("currencies", True),
    "6B": ("currencies", True),
    "6C": ("currencies", True),
    "6J": ("currencies", True),
    "6S": ("currencies", True),
    "M6A": ("currencies", True),
    "M6E": ("currencies", True),
    "6E": ("currencies", False),
    # energy
    "CL": ("energy", True),
    "MCL": ("energy", True),
    "MNG": ("energy", True),
    "NG": ("energy", True),
    "QM": ("energy", True),
    # indices
    "ES": ("indices", True),
    "M2K": ("indices", True),
    "MES": ("indices", True),
    "MNQ": ("indices", True),
    "MYM": ("indices", True),
    "NQ": ("indices", True),
    "RTY": ("indices", True),
    "YM": ("indices", True),
    # metals (ALL active as of AS_OF — the stale "suspended" claim is corrected)
    "GC": ("metals", True),
    "HG": ("metals", True),
    "MGC": ("metals", True),
    "PL": ("metals", True),
    "SI": ("metals", True),
    "SIL": ("metals", False),
    # rates
    "UB": ("rates", True),
    "ZB": ("rates", True),
    "ZF": ("rates", True),
    "ZN": ("rates", True),
    "ZT": ("rates", True),
    "SR3": ("rates", False),
    # crypto
    "MBT": ("crypto", False),
    "MET": ("crypto", False),
}

INSTRUMENT_FAMILY: dict[str, str] = {s: fam for s, (fam, _a) in _INSTRUMENTS_SNAPSHOT.items()}
GLOBAL_ACTIVE: dict[str, bool] = {s: act for s, (_f, act) in _INSTRUMENTS_SNAPSHOT.items()}

# Stable display order: family group, then symbol.
_FAMILY_ORDER = ("indices", "energy", "metals", "currencies", "rates", "agriculture", "crypto")


def _instrument_sort_key(symbol: str) -> tuple[int, str]:
    fam = INSTRUMENT_FAMILY.get(symbol, "zzz")
    fam_idx = _FAMILY_ORDER.index(fam) if fam in _FAMILY_ORDER else len(_FAMILY_ORDER)
    return (fam_idx, symbol)


INSTRUMENTS: tuple[str, ...] = tuple(sorted(_INSTRUMENTS_SNAPSHOT.keys(), key=_instrument_sort_key))


# ==============================================================================
# PER-FIRM overrides. Only cells with EVIDENCE appear here; absent cells resolve
# to UNKNOWN (for globally-active symbols) or DISALLOWED (globally-inactive).
#
# Each value is (state, provenance). Provenance must name the evidence + date so
# a reader can weigh the assertion. NEVER add an ALLOWED/DISALLOWED cell without
# real provenance — UNKNOWN is the correct honest default.
# ==============================================================================
# Live-fill ground truth: instruments with a role='live' seat on the firm right
# now are demonstrably tradable there (payout-eligibility assumed; operator
# should confirm payout rules for completeness).
_LIVE_FILL = f"live-fill evidence (role='live' seat), dora prod {AS_OF}; payout-eligibility assumed, operator-confirm"
# Apex metals re-enable: operator report (#698) + instruments.active=t + apex
# bench seats on GC/SI/PL. Supersedes the stale AGENTS.md blanket ban (#440:
# availability is DB-driven, not a hardcoded set).
_APEX_METALS = f"operator report (#698) + instruments.active=t + apex bench seats, {AS_OF}; supersedes stale AGENTS.md ban"

# ------------------------------------------------------------------------------
# Per-firm DISALLOWED evidence (#1324). The FIRST per-firm ban in the matrix —
# a firm-specific restriction `instruments.active` structurally cannot express
# (ZN is globally active and traded fine on other firms; only Tradeify bans it).
#
# Tradeify carries NO US treasury/rates products. Its supported-products article
# enumerates a CLOSED list ("only products listed in the tables above are
# supported") whose full symbol set is:
#   6A 6B 6C 6E 6J 6S CL EMD ES GC GF HE HG LE M2K M6A M6E MCL MES MGC MNQ MYM
#   NG NKD NQ PA PL QG QM QO RTY SI YM ZC ZL ZM ZS ZW  (+ EUREX index/bond)
# The only bond futures offered are EUREX (FGBL/FGBM/FGBS/FGBX); the entire CBOT
# treasury complex (ZN/ZB/ZF/ZT/UB) is absent. CBOT appears as a supported
# exchange only because of the grains (ZC/ZL/ZM/ZS/ZW) — NOT the rates board.
#
# Confirmed the expensive way on 2026-07-28: seat 560 (ZN on TDFYSL50762429131)
# had all six orders broker-rejected with
#   "Your maximum order quantity has been met... Limit: 0 Current: 2.
#    Scope: ZNU6 Rule #3527"
# — a max-qty-0 rule, i.e. the product is not enabled on the account at all.
_TRADEIFY_NO_RATES = (
    "Tradeify supported-products article (help.tradeify.co art. 10468222, "
    "article-dated 2026-05-20, re-read 2026-07-29) lists a CLOSED product set "
    "containing NO US treasury futures — only EUREX bond futures. Corroborated "
    "by broker rejection 'max order quantity Limit: 0 Scope: ZNU6 Rule #3527' on "
    "seat 560, 2026-07-28 (#1324)."
)

# Live-fill sets below were derived from the CORRECT firm join
# (prop_farm_accounts.sim_account_id = live_strategies.sim_account_id) on dora
# prod 2026-06-20 — see the --audit SQL note. Note metals appear live on
# multiple firms (apex SI; bulenox GC/PL/SI; goat MGC), independently
# corroborating that the old "metals suspended" claim was stale fleet-wide.
FIRM_OVERRIDES: dict[str, dict[str, tuple[str, str]]] = {
    "apex": {
        # Live-fill evidence
        "CL": (ALLOWED, _LIVE_FILL),
        "M2K": (ALLOWED, _LIVE_FILL),
        "MNQ": (ALLOWED, _LIVE_FILL),
        "SI": (ALLOWED, _LIVE_FILL),
        "YM": (ALLOWED, _LIVE_FILL),
        # Metals re-enabled (the headline correction for this issue) — not yet
        # live on apex but operator-reported + globally active + on apex bench.
        "GC": (ALLOWED, _APEX_METALS),
        "MGC": (ALLOWED, _APEX_METALS),
        "HG": (ALLOWED, _APEX_METALS),
        "PL": (ALLOWED, _APEX_METALS),
    },
    "bulenox": {
        "CL": (ALLOWED, _LIVE_FILL),
        "ES": (ALLOWED, _LIVE_FILL),
        "GC": (ALLOWED, _LIVE_FILL),
        "MNQ": (ALLOWED, _LIVE_FILL),
        "NQ": (ALLOWED, _LIVE_FILL),
        "PL": (ALLOWED, _LIVE_FILL),
        "RTY": (ALLOWED, _LIVE_FILL),
        "SI": (ALLOWED, _LIVE_FILL),
    },
    "goat": {
        "MCL": (ALLOWED, _LIVE_FILL),
        "MGC": (ALLOWED, _LIVE_FILL),
        "MNQ": (ALLOWED, _LIVE_FILL),
    },
    "tradeify": {
        "CL": (ALLOWED, _LIVE_FILL),
        "ES": (ALLOWED, _LIVE_FILL),
        "MNQ": (ALLOWED, _LIVE_FILL),
        "QM": (ALLOWED, _LIVE_FILL),
        "RTY": (ALLOWED, _LIVE_FILL),
        "YM": (ALLOWED, _LIVE_FILL),
        # Rates family — the whole CBOT treasury board is absent from Tradeify's
        # closed product list (#1324). Globally active, allowed elsewhere, banned here.
        "UB": (DISALLOWED, _TRADEIFY_NO_RATES),
        "ZB": (DISALLOWED, _TRADEIFY_NO_RATES),
        "ZF": (DISALLOWED, _TRADEIFY_NO_RATES),
        "ZN": (DISALLOWED, _TRADEIFY_NO_RATES),
        "ZT": (DISALLOWED, _TRADEIFY_NO_RATES),
    },
    # mffu / lucid / blueguardian / blusky / tradeday: no live seats yet — every
    # globally-active cell resolves to UNKNOWN (needs operator verification).
}


class Availability(NamedTuple):
    state: str
    provenance: str
    caveat: Optional[str] = None


# Suffix like ".v.0" / ".v.1" appended to instrument_id (continuous contract).
_SUFFIX_RE = re.compile(r"\.[A-Za-z]\.\d+$")


def base_symbol(instrument_id: str) -> str:
    """Strip the continuous-contract suffix + normalize case: 'es.v.0' -> 'ES'.

    GLOBAL_ACTIVE keys are uppercase; uppercasing here keeps a lower/mixed-case
    instrument_id from missing the snapshot and fail-opening a disallowed symbol.
    """
    return _SUFFIX_RE.sub("", instrument_id.strip()).upper()


def is_known_firm(firm: str) -> bool:
    """True iff `firm` is in the canonical FIRMS roster (case-insensitive)."""
    return firm.lower().strip() in FIRMS


def availability(firm: str, instrument_id: str) -> Availability:
    """Resolve the availability of an instrument for a firm.

    Resolution order (#440-respecting):
      1. Globally inactive (`instruments.active=f`) -> DISALLOWED for every firm.
      2. A FIRM_OVERRIDES cell -> that state + provenance.
      3. Otherwise -> UNKNOWN (globally active but unverified for this firm).

    Raises ValueError on a firm not in FIRMS. This is deliberate fail-LOUD: a
    #695 hard-exclude consumer that silently got UNKNOWN for an unrecognized
    firm would exclude NOTHING (a payout landmine), so an unknown firm must be a
    visible config error, not a quiet pass. Callers handling DB-sourced firms
    (which may legitimately predate a matrix entry) should pre-check
    `is_known_firm()` — `audit_seats()` does.
    """
    firm = firm.lower().strip()
    if firm not in FIRMS:
        raise ValueError(
            f"unknown firm '{firm}' — not in FIRMS roster {FIRMS}. "
            f"Add it to firm_instrument_matrix.FIRMS (+ FIRM_OVERRIDES) before querying."
        )
    symbol = base_symbol(instrument_id)

    if symbol not in GLOBAL_ACTIVE:
        return Availability(
            UNKNOWN,
            f"symbol '{symbol}' not in instruments snapshot ({AS_OF}); re-snapshot the instruments table",
        )

    if not GLOBAL_ACTIVE[symbol]:
        return Availability(
            DISALLOWED,
            f"instruments.active=f (global) as of {AS_OF}",
        )

    override = FIRM_OVERRIDES.get(firm, {}).get(symbol)
    if override is not None:
        state, prov = override
        return Availability(state, prov)

    return Availability(
        UNKNOWN,
        f"globally active but no per-firm evidence for '{firm}' — needs operator verification",
    )


def is_tradable(firm: str, instrument_id: str) -> bool:
    """True only when the instrument is verified ALLOWED for the firm.

    Conservative by design: UNKNOWN and CAVEAT are NOT auto-tradable for a
    hard-exclude consumer. A consumer that wants to allow CAVEAT should call
    `availability()` and inspect the state explicitly.
    """
    return availability(firm, instrument_id).state == ALLOWED


def is_payout_safe_excluded(firm: str, instrument_id: str) -> bool:
    """True when a #695 promotion hard-exclude SHOULD fire (DISALLOWED only).

    UNKNOWN does NOT hard-exclude (it is a verification gap, not a known ban) —
    surface UNKNOWN seats for operator review instead of silently excluding them.

    Two independent things resolve DISALLOWED (#1324):
      * GLOBAL — `instruments.active = false` (mirrored in SQL by that column).
      * PER-FIRM — a DISALLOWED cell in FIRM_OVERRIDES. `instruments.active`
        structurally CANNOT express this (the instrument is globally active and
        legal on other firms), so the SQL enforcement path mirrors it through the
        materialized `firm_instrument_policy` table instead. Keep that table's
        seed in lockstep with `per_firm_disallowed_cells()` — the equivalence
        test pins it.
    """
    return availability(firm, instrument_id).state == DISALLOWED


def per_firm_disallowed_cells() -> tuple[tuple[str, str, str], ...]:
    """Every per-firm DISALLOWED cell as (firm, symbol, provenance), sorted.

    The seed contract for the SQL `firm_instrument_policy` table. Global bans are
    deliberately EXCLUDED — those already enforce via `instruments.active=false`,
    and duplicating them into the per-firm table would create two sources of
    truth for the same ban.
    """
    return tuple(
        sorted(
            (firm, symbol, prov)
            for firm, cells in FIRM_OVERRIDES.items()
            for symbol, (state, prov) in cells.items()
            if state == DISALLOWED
        )
    )


# ==============================================================================
# Seat audit — report-only (acceptance criterion: do NOT auto-disable)
# ==============================================================================
class SeatRow(NamedTuple):
    firm: Optional[str]
    instrument_id: str
    role: str
    seats: int


def audit_seats(rows: Iterable[SeatRow]) -> dict[str, list[dict]]:
    """Audit current seats against the matrix. Pure function — no DB access.

    Returns buckets:
      * 'disallowed' — seats on instruments the firm is known not to trade/pay
                       out on (payout-risk landmines; report, do not auto-disable).
      * 'unknown'    — seats on instruments unverified for the firm (needs check).
      * 'unattributed' — seats with no firm (sim/unassigned); cannot be matrixed.
      * 'unknown_firm' — seats on a firm not yet in the FIRMS roster (a firm that
                         got an account before being added to the matrix; surface,
                         don't crash).
    Rows resolving to ALLOWED/CAVEAT are valid and omitted.
    """
    out: dict[str, list[dict]] = {
        "disallowed": [],
        "unknown": [],
        "unattributed": [],
        "unknown_firm": [],
    }
    for r in rows:
        firm = (r.firm or "").lower().strip()
        symbol = base_symbol(r.instrument_id)
        rec = {
            "firm": r.firm,
            "instrument": r.instrument_id,
            "symbol": symbol,
            "role": r.role,
            "seats": r.seats,
        }
        if not firm:
            out["unattributed"].append(rec)
            continue
        if not is_known_firm(firm):
            out["unknown_firm"].append(rec)
            continue
        av = availability(firm, r.instrument_id)
        rec["provenance"] = av.provenance
        if av.state == DISALLOWED:
            out["disallowed"].append(rec)
        elif av.state == UNKNOWN:
            out["unknown"].append(rec)
    return out


# ==============================================================================
# Markdown rendering — the doc snapshot is generated from this (single source of
# truth; a drift test asserts the doc matches). BEGIN/END markers are stable.
# ==============================================================================
MATRIX_BEGIN = "<!-- BEGIN GENERATED MATRIX (firm_instrument_matrix.py --render) -->"
MATRIX_END = "<!-- END GENERATED MATRIX -->"

_STATE_GLYPH = {
    ALLOWED: "✅",
    DISALLOWED: "🚫",
    UNKNOWN: "❔",
    CAVEAT: "⚠️",
}


def render_markdown() -> str:
    """Render the firm × instrument matrix as a Markdown table (glyph cells)."""
    header = "| Instrument | Family | " + " | ".join(FIRMS) + " |"
    sep = "|" + "---|" * (len(FIRMS) + 2)
    lines = [
        MATRIX_BEGIN,
        f"_Matrix as of {AS_OF}. Legend: ✅ allowed · 🚫 disallowed · ❔ unknown/needs-verification · ⚠️ caveat._",
        "",
        header,
        sep,
    ]
    for symbol in INSTRUMENTS:
        fam = INSTRUMENT_FAMILY[symbol]
        cells = [_STATE_GLYPH[availability(f, symbol).state] for f in FIRMS]
        lines.append(f"| {symbol} | {fam} | " + " | ".join(cells) + " |")
    lines.append(MATRIX_END)
    return "\n".join(lines)


# ==============================================================================
# CLI
# ==============================================================================
def _run_audit_cli() -> int:
    """Query current seats from the engine DB and print the audit report."""
    # Local imports: keep the module import-time DB-free so tests stay pure.
    from sqlalchemy import text

    from src.database.connection import get_db

    # NOTE: live_strategies.sim_account_id is a FK to sim_accounts.id, and
    # prop_farm_accounts links to the SAME sim_accounts.id via its OWN
    # sim_account_id column (NOT prop_farm_accounts.id — a different id space).
    # So the firm join is pf.sim_account_id = ls.sim_account_id, mirroring the
    # canonical chain in api/src/routes/winners.ts:1141. Joining pf.id here would
    # mis-attribute seats on a coincidental id collision (verified 2026-06-20).
    sql = text(
        """
        SELECT pf.firm AS firm, w.instrument_id AS instrument_id,
               ls.role AS role, COUNT(*) AS seats
        FROM live_strategies ls
        JOIN winners w ON w.id = ls.winner_id
        LEFT JOIN prop_farm_accounts pf ON pf.sim_account_id = ls.sim_account_id
        GROUP BY pf.firm, w.instrument_id, ls.role
        ORDER BY pf.firm, w.instrument_id, ls.role
        """
    )
    rows: list[SeatRow] = []
    with get_db() as db:
        for rec in db.execute(sql):
            rows.append(SeatRow(rec.firm, rec.instrument_id, rec.role, rec.seats))

    report = audit_seats(rows)
    print(f"=== Seat audit vs per-firm matrix (as of {AS_OF}) ===")
    for bucket, label in (
        ("disallowed", "🚫 DISALLOWED (payout-risk — report, do NOT auto-disable)"),
        ("unknown", "❔ UNKNOWN (needs operator verification)"),
        ("unknown_firm", "⁇ UNKNOWN FIRM (firm not in matrix roster — add it)"),
        ("unattributed", "— UNATTRIBUTED (no firm; sim/unassigned)"),
    ):
        recs = report[bucket]
        print(f"\n{label}: {len(recs)} row(s)")
        for rec in recs:
            firm = rec.get("firm") or "(none)"
            print(f"  {firm:<13} {rec['instrument']:<10} {rec['role']:<7} x{rec['seats']}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Per-firm tradable instrument matrix (#698)")
    p.add_argument("--render", action="store_true", help="print the Markdown matrix")
    p.add_argument("--audit", action="store_true", help="audit current seats vs the matrix (queries DB)")
    args = p.parse_args(argv)

    if args.render:
        print(render_markdown())
        return 0
    if args.audit:
        return _run_audit_cli()
    p.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
