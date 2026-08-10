"""Stale-tick prevention detector (issue #571 Ask #2).

Root cause it guards (2026-06-10, 2026-06-11 incidents): the NinjaTrader
sim-master's market-data feed for an instrument (GC) FROZE while the broker
kept trading, so fills came back at a stale, frozen price. #564's round-trip
detector flags the SYMPTOM *after* booking, and a corrupted booking can even
blind it (#577 — exit booked == entry → |move|=0 → detector sees a flat trade).
Detection-after-booking is structurally fragile; this layer is timestamp-based
PREVENTION: compare the NT master's last-tick time for an instrument against the
executor's OWN live IBKR bar freshness. When NT's tick clock has frozen (older
than a threshold) WHILE the IBKR feed for the same instrument is proven-live,
the NT feed is suspect and any fill it produces may be stale.

Why timestamp-based, not price-based (issue #571): an entry-time IBKR-mark
comparison cannot separate the ~22-25pt gold `.v.0` frame offset from a genuine
stale fill (the 15:01 staleness was *smaller* than the frame offset), and a live
price-gate on gold is actively dangerous — the #476/#550 phantom-disable
incidents are the receipts. The robust prevention signal is the tick CLOCK.

Design contract:
  * PURE + stdlib-only (no ib_async / pandas / SQLAlchemy import) so it unit-tests
    on any host without the heavy executor stack.
  * DETECTION-ONLY *in this module*: it computes findings; the executor owns the
    alarm and the gate. The gate is ARMED as of #1437 — `_stale_tick_entry_block`
    blocks a NEW ENTRY whose traded contract is a suspect that persisted across
    `ralph_stale_tick_persistence_probes` probes AND whose root is inside
    `ralph_stale_tick_entry_gate_roots` (default `GC,MGC`, from the 2026-07-23→
    08-10 soak). Every other root stays observe-only and only logs the entry it
    WOULD have blocked. Nothing in THIS module blocks a trade, and no path gates
    an exit or a flatten — the gate is reachable only from the flat-seat entry path.
  * FAIL-SAFE on missing data (ISC-4): a MISSING NT heartbeat is UNKNOWN, never
    stale. The detector emits ZERO findings from absent data — the addon may not
    be deployed / subscribed yet, and the heartbeat table starts empty. It fires
    ONLY when a heartbeat EXISTS and is old AND the IBKR reference feed is
    proven-fresh. This is the graduated "when the gate's input is absent, default
    to the fail-safe" rule: for an observe-only detector the fail-safe is *silence*
    (never fabricate a stale finding from missing data — otherwise every instrument
    alarms the moment the feature deploys against an empty table).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Optional


@dataclass(frozen=True)
class StaleTickFinding:
    """One instrument whose NT tick clock is frozen while IBKR is live."""

    root: str                  # normalized traded root symbol, e.g. "GC"
    instrument_id: str         # md_feed key that referenced it, e.g. "GC.v.0"
    nt_last_tick_age_s: float   # age of the NT master's last tick (seconds)
    ibkr_bar_age_s: float       # age of the executor's IBKR reference bar (seconds)
    nt_contract: Optional[str] = None  # canonical NT contract, e.g. "GC 08-26"


def normalize_root(symbol: Optional[str]) -> str:
    """Reduce an NT FullName or an md_feed instrument_id to a comparable root.

    "GC 06-26"  -> "GC"     (drop the contract-month suffix; mirrors
                             reconciler.base_symbol which splits on the first space)
    "MGC 08-26" -> "MGC"
    "GC.v.0"    -> "GC"     (drop the continuous-contract ".v.0" suffix)
    "MGC.v.0"   -> "MGC"
    ""/None     -> ""

    Case-folded to upper so the NT and md_feed sides join regardless of casing.
    NB "GC" and "MGC" stay distinct — a micro seat and a full-size seat are
    different instruments and must not cross-attribute staleness.
    """
    s = (symbol or "").strip()
    if not s:
        return ""
    s = s.split(" ", 1)[0].strip()        # "GC 06-26" -> "GC"
    if s.endswith(".v.0"):
        s = s[: -len(".v.0")]              # "GC.v.0" -> "GC"
    return s.upper()


_MONTH_ABBR_TO_MM = {
    "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04",
    "MAY": "05", "JUN": "06", "JUL": "07", "AUG": "08",
    "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12",
}


def canonical_nt_contract(symbol: Optional[str]) -> str:
    """Canonicalize an NT contract to ``ROOT MM-YY`` for per-contract joins.

    The heartbeat exporter currently emits NT FullName-like values such as
    ``"SI SEP26"`` while CrossTrade resolves orders as ``"SI 09-26"``. A
    root-only join is acceptable for observe-only alarms, but a real entry gate
    must not let a fresh back-month tick mask a frozen traded/front contract (or
    vice versa) on roll days. Empty / root-only inputs return ``""`` so callers
    can fail-safe to UNKNOWN instead of fabricating a stale contract.
    """
    raw = (symbol or "").strip().upper()
    if not raw:
        return ""
    parts = raw.split()
    if len(parts) < 2:
        return ""
    root = normalize_root(parts[0])
    month_year = parts[1].replace("-", "")
    if len(month_year) == 4 and month_year[:2].isdigit() and month_year[2:].isdigit():
        return f"{root} {month_year[:2]}-{month_year[2:]}"
    if len(month_year) == 5 and month_year[:3] in _MONTH_ABBR_TO_MM and month_year[3:].isdigit():
        return f"{root} {_MONTH_ABBR_TO_MM[month_year[:3]]}-{month_year[3:]}"
    return ""


def _to_aware_utc(ts: Optional[datetime]) -> Optional[datetime]:
    """Normalize any datetime to tz-aware UTC (ISC-5).

    A tz-NAIVE datetime — the shape a Postgres `TIMESTAMP` column or md_feed
    (which strips tzinfo, ibkr_feed.py) yields — is treated as already-UTC.
    A tz-aware datetime is converted to UTC. This is the graduated
    naive-vs-aware gotcha: comparing a naive DB timestamp to
    `datetime.now(timezone.utc)` otherwise raises TypeError, which upstream
    would swallow and silently degrade.
    """
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _age_s(now_utc: datetime, ts: Optional[datetime]) -> Optional[float]:
    """Age of `ts` relative to `now_utc`, in seconds; None if `ts` is None.

    Both operands are normalized to aware-UTC first so a mixed naive/aware pair
    never raises. A future timestamp (clock skew) yields a negative age, which
    the caller treats as "fresh" — never "stale".
    """
    ats = _to_aware_utc(ts)
    if ats is None:
        return None
    anow = _to_aware_utc(now_utc)
    return (anow - ats).total_seconds()


def _lookup_nt_tick(
    nt_last_tick_utc: Mapping[str, Optional[datetime]], root: str
) -> Optional[datetime]:
    """Find the NT heartbeat for a root, normalizing the heartbeat keys too.

    The NT side may key by FullName ("GC 06-26") or by bare root ("GC") depending
    on how the addon reports; normalize both sides so the join is robust. When
    several heartbeat keys collapse to the same root (a micro + a full-size both
    trading, or a mid-roll dual contract), keep the FRESHEST — a live tick on any
    contract of the root proves that root's feed is not frozen. This root-level
    fallback is observe-only; entry-gating passes an exact contract map and uses
    _lookup_nt_tick_for_contract instead.
    """
    freshest: Optional[datetime] = None
    for key, ts in nt_last_tick_utc.items():
        if normalize_root(key) != root:
            continue
        ats = _to_aware_utc(ts)
        if ats is None:
            continue
        if freshest is None or ats > freshest:
            freshest = ats
    return freshest


def _lookup_nt_tick_for_contract(
    nt_last_tick_utc: Mapping[str, Optional[datetime]], contract: str
) -> Optional[datetime]:
    """Find the freshest NT heartbeat for one canonical contract."""
    canonical = canonical_nt_contract(contract)
    if not canonical:
        return None
    freshest: Optional[datetime] = None
    for key, ts in nt_last_tick_utc.items():
        if canonical_nt_contract(key) != canonical:
            continue
        ats = _to_aware_utc(ts)
        if ats is None:
            continue
        if freshest is None or ats > freshest:
            freshest = ats
    return freshest


def detect_stale_ticks(
    *,
    now_utc: datetime,
    ibkr_last_bar_utc: Mapping[str, Optional[datetime]],
    nt_last_tick_utc: Mapping[str, Optional[datetime]],
    nt_stale_threshold_s: float,
    ibkr_fresh_max_age_s: float,
    instrument_nt_contracts: Optional[Mapping[str, str]] = None,
) -> list[StaleTickFinding]:
    """Return the instruments whose NT tick clock is frozen while IBKR is live.

    Args:
        now_utc: reference "now" (aware or naive UTC).
        ibkr_last_bar_utc: instrument_id ("GC.v.0") -> last IBKR bar UTC time.
            This is the executor's OWN feed-freshness signal (md_feed.get_bars
            last-bar timestamp) and is the set of instruments we care about (the
            live seats). None means "IBKR bar unknown" for that instrument.
        nt_last_tick_utc: root/FullName -> the NT master's last-tick UTC time,
            from the `nt_tick_heartbeats` table. A key absent here is a MISSING
            heartbeat → UNKNOWN (never stale).
        nt_stale_threshold_s: fire when the NT tick age exceeds this (strict >).
        ibkr_fresh_max_age_s: the IBKR reference bar must be younger than this to
            attribute staleness to NT. If IBKR is itself quiet (overnight, halt,
            or its own drop), we cannot say NT is the frozen side → no finding.
        instrument_nt_contracts: optional md_feed instrument_id -> expected NT
            traded contract (``ROOT MM-YY`` / ``ROOT MONYY``). When present for an
            instrument, the NT lookup is per-contract instead of root-freshest so
            a live back month cannot mask the traded/front contract on roll days.

    Fail-safe (ISC-4): emits nothing for a missing NT heartbeat or an
    unproven-fresh IBKR reference. Only a heartbeat that EXISTS and is old, with a
    PROVEN-FRESH IBKR bar, produces a finding.
    """
    findings: list[StaleTickFinding] = []
    for instrument_id, ibkr_ts in ibkr_last_bar_utc.items():
        root = normalize_root(instrument_id)
        if not root:
            continue

        # 1) IBKR reference feed must be PROVEN FRESH, else we cannot attribute
        #    the staleness to NT (both feeds could be legitimately quiet).
        ibkr_age = _age_s(now_utc, ibkr_ts)
        if ibkr_age is None or ibkr_age > ibkr_fresh_max_age_s:
            continue

        # 2) NT heartbeat must EXIST. Missing == UNKNOWN, never stale (fail-safe).
        nt_contract = ""
        if instrument_nt_contracts is not None and instrument_id in instrument_nt_contracts:
            nt_contract = canonical_nt_contract(instrument_nt_contracts[instrument_id])
            nt_ts = _lookup_nt_tick_for_contract(nt_last_tick_utc, nt_contract)
            root = normalize_root(nt_contract) or root
        else:
            nt_ts = _lookup_nt_tick(nt_last_tick_utc, root)
        nt_age = _age_s(now_utc, nt_ts)
        if nt_age is None:
            continue

        # 3) NT tick clock frozen past the threshold while IBKR is live -> suspect.
        #    Strict > so the exact boundary does NOT fire.
        if nt_age > nt_stale_threshold_s:
            findings.append(
                StaleTickFinding(
                    root=root,
                    instrument_id=instrument_id,
                    nt_last_tick_age_s=nt_age,
                    ibkr_bar_age_s=ibkr_age,
                    nt_contract=nt_contract or None,
                )
            )
    return findings
