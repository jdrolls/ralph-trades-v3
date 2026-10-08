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
    `ralph_stale_tick_persistence_probes` probes AND either (a) whose root is
    inside `ralph_stale_tick_entry_gate_roots` (default `GC,MGC`, from the
    2026-07-23→08-10 soak) or (b) — since #2140 — whose NT clock has been dead
    for at least `ralph_stale_tick_entry_gate_sustained_freeze_seconds` (default
    900s; see `is_sustained_freeze`). #1437 kept non-metal roots observe-only for
    fear of false blocks on thin contracts; the 2026-09-28→10-08 per-entry
    would-block evidence answered that: every out-of-scope would-block was either
    <=600s old (thin-contract gaps, still observe-only) or >3,600s old (the NT feed
    frozen fleet-wide, the 2026-10-08 NG/ZB copier incident), with nothing in
    between. Short, thin-contract suspects outside the scope still only log the
    entry they WOULD have blocked. `retain_unconfirmed_suspects` keeps a confirmed
    suspect armed across a probe whose IBKR reference was merely unproven, so the
    gate cannot be slipped between probes. Nothing in THIS module blocks a trade,
    and no path gates an exit or a flatten — the gate is reachable only from the
    flat-seat entry path.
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

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Optional


# ── Stale-tick MODE (issue #1537) ──────────────────────────────────────────
# A `stale_tick_suspect` says "NT's clock is behind"; it does NOT say WHY, and
# the two live causes need opposite operator responses:
#
#   FROZEN  — the clock is not advancing at all. Either the feed died, or (the
#             2026-07-30 → 08-05 gold case) the contract we are BOUND to stopped
#             printing trades because it entered its delivery period. GC AUG26's
#             prints collapsed 72,668/session (07-22) → 392 (07-31) → 30 (08-04)
#             while IBKR's continuous `GC.v.0` reference stayed live; the roll to
#             GC DEC26 on 2026-08-06 restored it to a 1-3s clock immediately.
#   DELAYED — the clock IS advancing 1:1 with wall time, just at a fixed offset
#             behind it, and it NEVER catches up. On 2026-07-23 NT restarted at
#             12:11:30Z and came back logging "Instrument with delayed data has
#             been detected" for 24 instruments at 12:13:19Z; every root's clock
#             then sat 600s ± 2s behind for two full sessions while ticks kept
#             flowing. This is NT's delayed-data fallback, fleet-wide.
#   INTERMITTENT — the feed is live and current, but this contract is thin
#             enough that a single gap between prints crossed the threshold. The
#             clock advances AND returns to real time inside the window. PL
#             OCT26, QM SEP26 and the CBOT treasuries do this 20-70 minutes a
#             session on a perfectly healthy day; it is a liquidity property of
#             the contract, not a fault of the feed.
#
# FROZEN and DELAYED are both genuine stale-fill hazards — a 10-minute-delayed
# feed drives the NT sim engine off 10-minute-old prices just as surely as a dead
# one. The mode is DIAGNOSTIC except for one narrow use (#2140): an INTERMITTENT
# verdict can never trigger the sustained-freeze widening of the entry gate
# (`is_sustained_freeze`); it never relaxes a scoped root. It exists so
# the next occurrence names itself in one log line instead of costing a 10-day
# investigation into feed entitlements that were never the problem.
FREEZE_MODE_FROZEN = "frozen"
FREEZE_MODE_DELAYED = "delayed"
FREEZE_MODE_INTERMITTENT = "intermittent"
FREEZE_MODE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class HeartbeatWindow:
    """One instrument's heartbeat rows aggregated over a recent window.

    Built by the executor from the same `nt_tick_heartbeats` scan the detector
    already runs, so classification costs no extra query. `tick_count` is the
    exporter's per-heartbeat Last-tick counter summed across the window.
    """

    first_received_utc: Optional[datetime]
    last_received_utc: Optional[datetime]
    first_last_tick_utc: Optional[datetime]
    last_last_tick_utc: Optional[datetime]
    tick_count: int
    samples: int
    # Smallest `received_at - last_tick_utc` seen in the window: how close the
    # clock ever got to real time. A delayed feed never gets close (it sat at
    # 598-616s for two sessions); a thin contract that merely gapped recovers to
    # ~1s the moment it prints again. This is what separates the two.
    min_lag_s: Optional[float] = None
    # Diagnostic provenance from the freshest heartbeat in this window. These
    # fields never participate in detection or gating; they make the alert name
    # the actual NT market-data source instead of forcing an operator to join the
    # append log during an incident (#1977).
    source: Optional[str] = None
    provider: Optional[str] = None


@dataclass(frozen=True)
class StaleTickFinding:
    """One instrument whose NT tick clock is frozen while IBKR is live."""

    root: str                  # normalized traded root symbol, e.g. "GC"
    instrument_id: str         # md_feed key that referenced it, e.g. "GC.v.0"
    nt_last_tick_age_s: float   # age of the NT master's last tick (seconds)
    ibkr_bar_age_s: float       # age of the executor's IBKR reference bar (seconds)
    nt_contract: Optional[str] = None  # canonical NT contract, e.g. "GC 08-26"
    mode: str = FREEZE_MODE_UNKNOWN    # #1537: frozen | delayed | unknown
    source: Optional[str] = None        # exporter source, e.g. nt_marketdata
    provider: Optional[str] = None      # owning NT connection, e.g. IBKR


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
_NUMERIC_MONTH_YEAR = re.compile(r"(?:[0-9]{2}-[0-9]{2}|[0-9]{4})")
_NAMED_MONTH_YEAR = re.compile(r"[A-Z]{3}[0-9]{2}")


def canonical_nt_contract(symbol: Optional[str]) -> str:
    """Canonicalize an NT contract to ``ROOT MM-YY`` for per-contract joins.

    The heartbeat exporter currently emits NT FullName-like values such as
    ``"SI SEP26"`` while CrossTrade resolves orders as ``"SI 09-26"``. A
    root-only join is acceptable for observe-only alarms, but a real entry gate
    must not let a fresh back-month tick mask a frozen traded/front contract (or
    vice versa) on roll days. Empty, root-only, or malformed inputs return ``""``
    so callers can fail-safe to UNKNOWN instead of fabricating a stale contract.
    """
    raw = (symbol or "").strip().upper()
    if not raw:
        return ""
    parts = raw.split()
    if len(parts) != 2:
        return ""
    root = normalize_root(parts[0])
    month_year = parts[1]
    if _NUMERIC_MONTH_YEAR.fullmatch(month_year):
        numeric_month = month_year[:2]
        numeric_year = month_year[-2:]
        if not 1 <= int(numeric_month) <= 12:
            return ""
        return f"{root} {numeric_month}-{numeric_year}"
    if _NAMED_MONTH_YEAR.fullmatch(month_year) and month_year[:3] in _MONTH_ABBR_TO_MM:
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


def _lookup_window(
    windows: Optional[Mapping[str, "HeartbeatWindow"]],
    *,
    contract: str,
    root: str,
) -> Optional["HeartbeatWindow"]:
    """Find the heartbeat window matching a finding, mirroring the tick lookup.

    Matches by canonical contract when one is known (the entry-gate path), else
    by root, keeping the FRESHEST candidate exactly as `_lookup_nt_tick` does so
    the window and the age it explains describe the same heartbeat key.
    """
    if not windows:
        return None
    canonical = canonical_nt_contract(contract) if contract else ""
    best: Optional[HeartbeatWindow] = None
    best_ts: Optional[datetime] = None
    for key, window in windows.items():
        if canonical:
            if canonical_nt_contract(key) != canonical:
                continue
        elif normalize_root(key) != root:
            continue
        ts = _to_aware_utc(window.last_last_tick_utc) if window else None
        if best is None or (ts is not None and (best_ts is None or ts > best_ts)):
            best, best_ts = window, ts
    return best


def classify_stale_mode(
    window: Optional[HeartbeatWindow],
    *,
    stale_threshold_s: float = 60.0,
    min_samples: int = 4,
    min_advance_ratio: float = 0.75,
    max_advance_ratio: float = 1.25,
    min_tick_rate_per_min: float = 1.0,
) -> str:
    """Name WHY an instrument's NT clock is behind.

    Two questions, asked in order, separate the three live shapes:

      1. **Does the clock advance?** ``advance_ratio`` is how far
         ``last_tick_utc`` moved divided by how much wall time passed. A live
         feed — delayed or not — tracks real time, so its ratio sits on 1.0. A
         frozen clock does not move: 0.0. ``tick rate`` guards the degenerate
         case where a nearly-dead contract prints twice far apart and fakes a
         high ratio: measured on the money-path DB over 2026-07-20 → 08-10, the
         07-23/24 delayed feed ran 237 ticks/min on ES and 12/min on the thinnest
         instrument (PL OCT26), while GC AUG26 inside its delivery period ran
         0.08/min. A 1/min floor sits two orders of magnitude clear of both.
      2. **Does it ever catch up?** ``min_lag_s`` is the closest the clock got to
         real time in the window. NT's delayed feed never got closer than ~598s
         across two entire sessions. A thin contract that merely gapped snaps
         back to ~1s on its next print — live feed, illiquid contract.

    So: not advancing → FROZEN. Advancing and never within the threshold →
    DELAYED. Advancing and it recovered → INTERMITTENT.

    Returns ``FREEZE_MODE_UNKNOWN`` whenever the window cannot support a verdict
    (too few samples, no elapsed wall time, missing timestamps). UNKNOWN is the
    fail-safe: UNKNOWN never suppresses a finding or a sustained-freeze block, so an unclassified
    finding is still a full-strength suspect — it just does not claim a cause.
    """
    if window is None or window.samples < min_samples:
        return FREEZE_MODE_UNKNOWN

    first_recv = _to_aware_utc(window.first_received_utc)
    last_recv = _to_aware_utc(window.last_received_utc)
    first_tick = _to_aware_utc(window.first_last_tick_utc)
    last_tick = _to_aware_utc(window.last_last_tick_utc)
    if first_recv is None or last_recv is None or first_tick is None or last_tick is None:
        return FREEZE_MODE_UNKNOWN

    wall_s = (last_recv - first_recv).total_seconds()
    if wall_s <= 0:
        return FREEZE_MODE_UNKNOWN

    advance_s = (last_tick - first_tick).total_seconds()
    ticks = max(0, int(window.tick_count or 0))
    if advance_s <= 0 and ticks <= 0:
        return FREEZE_MODE_FROZEN

    ratio = advance_s / wall_s
    tick_rate_per_min = ticks / (wall_s / 60.0)
    advancing = (
        min_advance_ratio <= ratio <= max_advance_ratio
        and tick_rate_per_min >= min_tick_rate_per_min
    )
    if not advancing:
        return FREEZE_MODE_FROZEN

    # The clock is live. Did it ever get back to real time inside the window?
    # An absent min_lag_s cannot answer that, so fall back to UNKNOWN rather
    # than guessing DELAYED — mislabelling a healthy thin contract as a feed
    # outage is the failure this mode exists to prevent.
    if window.min_lag_s is None:
        return FREEZE_MODE_UNKNOWN
    if float(window.min_lag_s) > stale_threshold_s:
        return FREEZE_MODE_DELAYED
    return FREEZE_MODE_INTERMITTENT


# #2140: shipped default of ralph_stale_tick_entry_gate_sustained_freeze_seconds;
# also the fail-toward-gating fallback for a non-finite/unparseable threshold.
SUSTAINED_FREEZE_DEFAULT_S = 900.0


def is_sustained_freeze(
    nt_last_tick_age_s: Optional[float],
    mode: Optional[str],
    threshold_s: float,
) -> bool:
    """True when a suspect's NT clock has been dead long enough to gate ANY root (#2140).

    The out-of-scope widening rule for the armed entry gate. Age is the
    load-bearing signal, not ``mode``: on 2026-10-08 a genuine 11-hour NG freeze
    flipped to ``mode=unknown`` mid-run (too few heartbeat samples in the window),
    while a healthy thin NG contract is labelled ``frozen`` at 63-300s overnight
    because its tick rate dips under 1/min. The only mode that can never be a
    sustained freeze is ``intermittent`` — by definition its clock advanced and
    returned to real time inside the window — so it is excluded explicitly.

    A FINITE ``threshold_s`` <= 0 is the explicit disable and restores the pure
    root-scope behaviour. A non-finite or unparseable threshold is NOT a disable:
    it falls back to ``SUSTAINED_FREEZE_DEFAULT_S`` (fail toward gating; #2140
    review — ``nan >= x`` is always False and ``inf`` never trips, so either would
    silently re-open the incident). Age: ``None``/``nan``/unparseable -> no verdict
    (False, never raises); ``+inf`` -> frozen forever, counts as sustained.
    """
    try:
        threshold = float(threshold_s)
    except (TypeError, ValueError, OverflowError):
        threshold = SUSTAINED_FREEZE_DEFAULT_S
    if not math.isfinite(threshold):
        threshold = SUSTAINED_FREEZE_DEFAULT_S
    if threshold <= 0 or nt_last_tick_age_s is None:
        return False
    if mode == FREEZE_MODE_INTERMITTENT:
        return False
    try:
        age = float(nt_last_tick_age_s)
    except (TypeError, ValueError, OverflowError):
        return False
    if math.isnan(age):
        return False
    return age >= threshold


def retain_unconfirmed_suspects(
    *,
    now_utc: datetime,
    previous_contracts: "set[str] | frozenset[str]",
    confirmed_contracts: "set[str] | frozenset[str]",
    tracked_contracts: "set[str] | frozenset[str]",
    nt_last_tick_utc: Mapping[str, Optional[datetime]],
    nt_stale_threshold_s: float,
) -> dict[str, float]:
    """Previous suspects an INCONCLUSIVE probe must not drop (#2140 slip-through).

    `detect_stale_ticks` skips an instrument whose IBKR reference is not proven
    fresh. That reference is the in-progress 1m bar aged by its OPEN timestamp,
    so a probe in the first seconds of a minute sees every instrument that has
    not printed yet in the new minute as >60s old and emits no finding — even
    though nothing about the NT side changed. Treating that silence as recovery
    dropped the contract from the suspect set and zeroed its persistence counter,
    which let an entry through between probes (2026-10-08 16:19:13, NG 11-26 at
    26,300s frozen) or demoted it to probe_pending.

    A previous suspect is retained only when ALL hold:
      * this probe did not already confirm it (no double counting);
      * a current seat still trades that exact contract (a roll or disable drops it);
      * its NT heartbeat EXISTS in this probe's window (missing stays UNKNOWN and
        fails open, exactly like the detector) and is STILL older than the
        stale threshold — i.e. NT has not printed since.

    Only a previously CONFIRMED suspect can be retained; an inconclusive probe
    can never create one. Returns contract -> current NT tick age (seconds).
    """
    kept: dict[str, float] = {}
    for contract in previous_contracts:
        if contract in confirmed_contracts or contract not in tracked_contracts:
            continue
        age = _age_s(now_utc, _lookup_nt_tick_for_contract(nt_last_tick_utc, contract))
        if age is None or age <= nt_stale_threshold_s:
            continue
        kept[contract] = age
    return kept


def detect_stale_ticks(
    *,
    now_utc: datetime,
    ibkr_last_bar_utc: Mapping[str, Optional[datetime]],
    nt_last_tick_utc: Mapping[str, Optional[datetime]],
    nt_stale_threshold_s: float,
    ibkr_fresh_max_age_s: float,
    instrument_nt_contracts: Optional[Mapping[str, str]] = None,
    nt_heartbeat_windows: Optional[Mapping[str, HeartbeatWindow]] = None,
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
        nt_heartbeat_windows: optional heartbeat-key -> `HeartbeatWindow` over the
            recent scan window, used to label each finding's `mode` (#1537). Keys
            are matched the same way the tick lookup matches — by contract when a
            contract is known, else by root. Absent/unmatched → `mode` stays
            UNKNOWN; classification never suppresses or creates a finding.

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
            window = _lookup_window(
                nt_heartbeat_windows, contract=nt_contract, root=root
            )
            findings.append(
                StaleTickFinding(
                    root=root,
                    instrument_id=instrument_id,
                    nt_last_tick_age_s=nt_age,
                    ibkr_bar_age_s=ibkr_age,
                    nt_contract=nt_contract or None,
                    mode=classify_stale_mode(
                        window, stale_threshold_s=nt_stale_threshold_s
                    ),
                    source=window.source if window else None,
                    provider=window.provider if window else None,
                )
            )
    return findings
