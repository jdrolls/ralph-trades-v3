#!/usr/bin/env python3
"""
Archetype-level execution-fidelity producer and guarded inheritance writer.

The producer retains the historical shadow ledger, publishes one current live
verdict per instrument/archetype key, and may promote only exact same-run bench
candidates through the database's scoped inheritance function. Strategy alpha
remains winner-specific through edge_status; reusable execution fidelity never
waives the per-seat T0 fatal guard.

derive_archetype_key stays narrow because refresh_bench.ts coverage-quorum
enrollment and pool_archetype_evidence already depend on that deployed key.
derive_planning_key is additive for bench-roster reports only.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import sys
from collections import defaultdict
from datetime import datetime


def _load_execution_verify():
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "execution_verify.py")
        spec = importlib.util.spec_from_file_location("execution_verify", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


_execution_verify = _load_execution_verify()

if _execution_verify is not None:
    DEFAULT_MIN_MATCHED = _execution_verify.DEFAULT_MIN_MATCHED
    DEFAULT_MIN_REGIMES = _execution_verify.DEFAULT_MIN_REGIMES
    DEFAULT_T1_RATE_THRESHOLD = _execution_verify.DEFAULT_T1_RATE_THRESHOLD
    HARD_MIN_MATCHED = _execution_verify.HARD_MIN_MATCHED
    _expected_contract_qty = _execution_verify._expected_contract_qty
    # #1517: the persisted regime-label codec. Canonical home is execution_verify (the producer
    # that writes the column); archetype_verify only reads it back to union across seats.
    REGIME_LABELS = _execution_verify.REGIME_LABELS
    encode_regime_labels = _execution_verify.encode_regime_labels
    decode_regime_labels = _execution_verify.decode_regime_labels
else:
    # Canonical values live in scripts/execution_verify.py; these fail-safe fallbacks keep
    # pure module import usable if the sibling script cannot be loaded. Surface the
    # degradation loudly (SFH MED): a silent threshold-fork would let future drift in the
    # canonical constants go undetected. stderr so the stdout SUMMARY stays parseable.
    print(
        "WARN: archetype_verify could not load scripts/execution_verify.py — using forked "
        "fallback thresholds; verify they still match the canonical source.",
        file=sys.stderr,
    )
    DEFAULT_MIN_MATCHED = 10
    DEFAULT_MIN_REGIMES = 2   # keep in sync with execution_verify.DEFAULT_MIN_REGIMES (#835)
    DEFAULT_T1_RATE_THRESHOLD = 0.90
    HARD_MIN_MATCHED = 2

    def _expected_contract_qty(contract_size):
        try:
            cs = float(contract_size if contract_size is not None else 1.0)
            if cs <= 0:
                return 1
            if cs < 1.0:
                return max(int(round(cs * 10)), 1)
            return max(int(cs), 1)
        except Exception:
            return 1

    # Keep in sync with execution_verify.REGIME_LABELS / encode_regime_labels /
    # decode_regime_labels (#1517). Degrading to an empty set here means the union
    # contributes nothing and pooled_regimes falls back to its pre-#1517 max() — a
    # strict undercount, never a loosened gate.
    REGIME_LABELS = ("chop", "high_vol", "low_vol", "trend")

    def encode_regime_labels(labels):
        try:
            allowed = set(REGIME_LABELS)
            seen = {str(label) for label in (labels or []) if str(label) in allowed}
            return ",".join(sorted(seen)) if seen else None
        except Exception:
            return None

    def decode_regime_labels(encoded):
        try:
            if encoded is None:
                return set()
            allowed = set(REGIME_LABELS)
            if isinstance(encoded, (list, tuple, set, frozenset)):
                return {str(item).strip() for item in encoded if str(item).strip() in allowed}
            return {part.strip() for part in str(encoded).split(",") if part.strip() in allowed}
        except Exception:
            return set()


# Jonathan explicitly authorized activation on 2026-07-15. Default ON, with a
# fail-closed environment kill switch for operational rollback.
INHERITANCE_OPERATOR_AUTHORIZED = True
INHERITANCE_ENABLED = INHERITANCE_OPERATOR_AUTHORIZED and os.getenv(
    "RALPH_ARCHETYPE_INHERITANCE_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}
# Fraction of LOADED seats that, if skipped on a row error, escalates the run to a systemic
# ALARM + non-zero exit (vs a silent healthy SUMMARY). Mirrors execution_verify's #512 contract.
SKIP_ALARM_FRACTION = 0.5
MIN_DISTINCT_SEATS_M = 3
INHERIT_MIN_MATCHED = 5
INHERIT_MIN_REGIMES = 1
# Conservative P&L-gap breach bound (live-minus-bt, size-normalized units). Must be
# calibrated by #991 before the flip; only consulted when armed.
DEMOTE_PNL_GAP_THRESHOLD = -50.0
# Keep the shared Layer-A archetype proof at 20 even though the ordinary per-seat
# L2 floor was lowered to 10 on 2026-07-15.  Pooling is a reusable claim consumed
# by many seats and therefore retains the larger evidence floor.
ARCHETYPE_MIN_MATCHED = 20
ARCHETYPE_MIN_REGIMES = DEFAULT_MIN_REGIMES
ARCHETYPE_T1_RATE = DEFAULT_T1_RATE_THRESHOLD
DIVERGENCE_STATUSES = frozenset({"exec_failed", "quarantined"})
GOLD_GATED_ROOTS = frozenset({"GC", "MGC", "SI", "SIL"})
# #1098: semantic contract versions.  These values intentionally exclude git
# revision and clock time: certificate identity changes only with material order
# execution semantics, not unrelated repository edits or calendar age.
ARCHETYPE_KEY_SCHEMA_VERSION = "archetype-key/v1"
EXECUTION_FINGERPRINT_SCHEMA_VERSION = "execution-fingerprint/v1"
EXECUTION_FINGERPRINT_COMPONENTS = {
    "executor_order_translation": "cross_trade_executor/v4.5",
    "strategy_signal_adapter": "strategy_signal_adapter/v3",
    "crosstrade_route_protocol_order_type": "crosstrade_webhook/v4.2:json:market_limit_stop",
    "bracket_sizing_quantity": "bracket_sizing/v2",
    "timing_session": "session_gate/v2",
    "instrument_contract_mapping_roll": "instrument_roll_mapping/v2",
    "fill_reconstruction_pnl_comparison": "execution_verify_reconstruction/v2",
}
# #2182 (#1901 GAP-3): a component bump that can only affect part of the archetype
# space is declared here instead of in EXECUTION_FINGERPRINT_COMPONENTS, so it
# invalidates only the certificates whose key it matches.
#   {component: {"<dimension>:<value>": "<version>"}}
# <dimension> is one archetype-key field (ARCHETYPE_KEY_DIMENSIONS).  A "root:"
# scope also covers the root's full/micro family (GC <-> MGC, SI <-> SIL, ...),
# read from ApexPhaseSimulator.INSTRUMENT_CONFIG["<root>"]["micro_equivalent"].
# A key with no matching override hashes byte-identically to the unscoped
# fingerprint.  Must stay a pure literal: execution_fingerprint_guard.py reads it
# with ast.literal_eval and accepts adding/changing an entry as a bump of that
# component.  Removing an entry is only accepted together with a base bump, and
# a base bump must rewrite (new version) or remove every entry for the component.
# A matched key's effective value is "<base>+scoped[<scope>=<version>,...]", so
# the base version always participates and a base bump re-keys every key.
EXECUTION_FINGERPRINT_SCOPED_OVERRIDES = {}
ARCHETYPE_KEY_DIMENSIONS = ("root", "scale", "entry_mechanic", "band")
# Closed value sets of the key fields; contract_scale / bracket_band /
# entry_mechanic_class below use these literals.  The fingerprint guard reads
# them with ast.literal_eval to reject a typo'd override scope, which would
# match no key and invalidate nothing (fail-open).
ARCHETYPE_SCALES = ("micro", "standard")
ARCHETYPE_BANDS = ("tight", "mid", "wide", "unknown")
ENTRY_MECHANIC_NAMED = ("limit_scalp", "stop_breakout", "limit_revert")
ENTRY_MECHANIC_STOP_BREAKOUT_TYPES = ("donchian", "orb")
ENTRY_MECHANIC_LIMIT_REVERT_TYPES = (
    "bb_squeeze", "bb_fade", "condor", "rsi_bounce", "vwap_bands", "grid_scalp", "micro_scalp",
)
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_APEX_CONFIG_PATH = os.path.join(_REPO_ROOT, "engine", "src", "core", "apex.py")
_STRATEGY_REGISTRY_PATH = os.path.join(_REPO_ROOT, "engine", "src", "strategies", "__init__.py")
_static_cache = {}


def _parse_file(path):
    import ast

    with open(path, "rb") as handle:
        return ast.parse(handle.read(), filename=path)


def _load_apex_instrument_config(path=_APEX_CONFIG_PATH):
    """ApexPhaseSimulator.INSTRUMENT_CONFIG, read statically.

    apex.py imports numba/pandas, so it is parsed, never imported.  Any failure
    raises: silently losing the family map would leave a GC-scoped bump unable
    to invalidate MGC certificates (fail-open).
    """
    import ast

    cache_key = ("apex", path)
    if cache_key in _static_cache:
        return _static_cache[cache_key]
    for node in _parse_file(path).body:
        if isinstance(node, ast.ClassDef) and node.name == "ApexPhaseSimulator":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "INSTRUMENT_CONFIG" for t in stmt.targets
                ):
                    config = ast.literal_eval(stmt.value)
                    if not isinstance(config, dict) or not config:
                        raise RuntimeError(f"{path}: INSTRUMENT_CONFIG is empty or not a dict")
                    _static_cache[cache_key] = config
                    return config
    raise RuntimeError(f"{path}: ApexPhaseSimulator.INSTRUMENT_CONFIG not found")


def _load_micro_equivalents(path=_APEX_CONFIG_PATH):
    """{full_root: micro_root} from the canonical cost table."""
    mapping = {
        str(root).upper(): str(cfg["micro_equivalent"]).upper()
        for root, cfg in _load_apex_instrument_config(path).items()
        if isinstance(cfg, dict) and cfg.get("micro_equivalent")
    }
    if not mapping:
        raise RuntimeError(f"{path}: INSTRUMENT_CONFIG declares no micro_equivalent")
    return mapping


def _load_strategy_registry_names(path=_STRATEGY_REGISTRY_PATH):
    """STRATEGY_REGISTRY keys, read statically (strategy modules import pandas/numba)."""
    import ast

    cache_key = ("registry", path)
    if cache_key in _static_cache:
        return _static_cache[cache_key]
    for node in _parse_file(path).body:
        target = None
        if isinstance(node, ast.AnnAssign):
            target = node.target
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == "STRATEGY_REGISTRY" and isinstance(node.value, ast.Dict):
            keys = node.value.keys
            if not keys or not all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in keys):
                raise RuntimeError(f"{path}: STRATEGY_REGISTRY keys must all be string literals")
            names = tuple(sorted(k.value for k in keys))
            _static_cache[cache_key] = names
            return names
    raise RuntimeError(f"{path}: STRATEGY_REGISTRY not found")


def instrument_root_family(root):
    """The root plus its full-size/micro counterpart(s); always contains root."""
    root = str(root).upper()
    family = {root}
    for full, micro in _load_micro_equivalents().items():
        if root in (full, micro):
            family.update((full, micro))
    return frozenset(family)


def known_scope_values(dimension):
    """Every value an archetype key can carry in ``dimension`` (exact case)."""
    if dimension == "root":
        roots = frozenset(str(r).upper() for r in _load_apex_instrument_config())
        return roots | frozenset(_load_micro_equivalents().values())
    if dimension == "scale":
        return frozenset(ARCHETYPE_SCALES)
    if dimension == "band":
        return frozenset(ARCHETYPE_BANDS)
    if dimension == "entry_mechanic":
        derived = {entry_mechanic_class(name, None) for name in _load_strategy_registry_names()}
        return frozenset(ENTRY_MECHANIC_NAMED) | frozenset(derived) | {"type:unknown"}
    raise ValueError(f"unknown archetype key dimension {dimension!r}")


def _parse_override_scope(scope):
    if not isinstance(scope, str) or ":" not in scope:
        raise ValueError(f"scoped override {scope!r} must be '<dimension>:<value>'")
    dimension, value = scope.split(":", 1)
    if dimension not in ARCHETYPE_KEY_DIMENSIONS or not value or "|" in value:
        raise ValueError(
            f"scoped override {scope!r}: dimension must be one of {ARCHETYPE_KEY_DIMENSIONS} "
            "with a non-empty value"
        )
    if value not in known_scope_values(dimension):
        # A typo'd scope would match no key and invalidate nothing (fail-open).
        raise ValueError(f"scoped override {scope!r}: {value!r} is not a known {dimension} value")
    return dimension, value


def _override_applies(dimension, value, key_fields):
    if key_fields is None:
        # Unparseable key: treat every override as applicable (most invalidating).
        return True
    actual = key_fields[ARCHETYPE_KEY_DIMENSIONS.index(dimension)]
    if dimension == "root":
        return actual.upper() in instrument_root_family(value)
    return actual == value


def resolve_execution_components(archetype_key, components=None, scoped_overrides=None):
    """Effective component vector for one archetype key.

    With no applicable override this returns exactly the base vector, so the
    fingerprint payload is byte-identical to the pre-#2182 derivation.
    """
    base = dict(components or EXECUTION_FINGERPRINT_COMPONENTS)
    overrides = EXECUTION_FINGERPRINT_SCOPED_OVERRIDES if scoped_overrides is None else scoped_overrides
    if not overrides:
        return base
    if not isinstance(overrides, dict):
        raise ValueError("scoped overrides must be a dict of {component: {scope: version}}")
    fields = archetype_key.split("|") if isinstance(archetype_key, str) else None
    if fields is not None and (len(fields) != len(ARCHETYPE_KEY_DIMENSIONS) or not all(fields)):
        fields = None
    effective = dict(base)
    for component, scopes in sorted(overrides.items()):
        if component not in base:
            raise ValueError(f"scoped override for unknown component {component!r}")
        if not isinstance(scopes, dict) or not scopes:
            raise ValueError(f"scoped overrides for {component!r} must be a non-empty dict")
        matched = []
        for scope, version in sorted(scopes.items()):
            dimension, value = _parse_override_scope(scope)
            if not isinstance(version, str) or not version or version == base[component]:
                raise ValueError(
                    f"scoped override {component}[{scope!r}] must be a non-empty version "
                    f"different from the base {base[component]!r}"
                )
            if _override_applies(dimension, value, fields):
                matched.append((scope, version))
        if matched:
            # The base version stays inside the effective value, so a later base
            # bump re-keys matched keys too (a scoped override never pins them).
            effective[component] = base[component] + "+scoped[" + ",".join(
                f"{scope}={version}" for scope, version in matched) + "]"
    return effective


def derive_execution_fingerprint(archetype_key, components=None, scoped_overrides=None):
    """Stable semantic identity for certificate lifecycle; never a source hash."""
    payload = {
        "fingerprint_schema_version": EXECUTION_FINGERPRINT_SCHEMA_VERSION,
        "key": archetype_key,
        "key_schema_version": ARCHETYPE_KEY_SCHEMA_VERSION,
        "components": dict(sorted(
            resolve_execution_components(archetype_key, components, scoped_overrides).items()
        )),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def _row_get(row, key, default=None):
    try:
        if hasattr(row, "_mapping"):
            return row._mapping.get(key, default)
        if isinstance(row, dict):
            return row.get(key, default)
        return getattr(row, key, default)
    except Exception:
        return default


def _safe_int(value, default=0):
    try:
        if value is None:
            return default
        return int(value)
    except Exception:
        return default


def instrument_root(instrument_id) -> str:
    try:
        root = str(instrument_id if instrument_id is not None else "").split(".")[0].upper()
        return root or "UNKNOWN"
    except Exception:
        return "UNKNOWN"


def contract_scale(contract_size) -> str:
    try:
        return "micro" if float(contract_size) < 1.0 else "standard"
    except Exception:
        return "standard"


def entry_mechanic_class(strategy_type, slippage_tier) -> str:
    try:
        tier = str(slippage_tier if slippage_tier is not None else "").strip().lower()
        stype = str(strategy_type if strategy_type is not None else "").strip()
        stype_l = stype.lower()
        if tier == "aggressive":
            return "limit_scalp"
        elif stype_l in ENTRY_MECHANIC_STOP_BREAKOUT_TYPES:
            return "stop_breakout"
        elif stype_l in ENTRY_MECHANIC_LIMIT_REVERT_TYPES:
            return "limit_revert"
        else:
            return f"type:{stype_l or 'unknown'}"
    except Exception:
        return "type:unknown"


def bracket_band(sl_ticks) -> str:
    try:
        if sl_ticks is None:
            return "unknown"
        ticks = float(sl_ticks)
        if ticks != ticks:
            return "unknown"
        if ticks <= 16:
            return "tight"
        elif ticks <= 40:
            return "mid"
        else:
            return "wide"
    except Exception:
        return "unknown"


def derive_archetype_key(instrument_id, contract_size, strategy_type, slippage_tier, sl_ticks) -> str:
    """Build the execution archetype key.

    Regime is not in the key; persisted regime coverage remains a pooled coverage
    dimension so the shadow phase can calibrate key granularity separately.
    """
    try:
        return (
            f"{instrument_root(instrument_id)}|"
            f"{contract_scale(contract_size)}|"
            f"{entry_mechanic_class(strategy_type, slippage_tier)}|"
            f"{bracket_band(sl_ticks)}"
        )
    except Exception:
        return "UNKNOWN|standard|type:unknown|unknown"


def timeframe_class(base_timeframe) -> str:
    """Bucket a base_timeframe string into a coarse class for bench-roster planning.

    Defensive: any unparseable/None input returns 'unknown'. Examples: '1m'/'2m'/'3m' -> 'scalp',
    '5m'/'10m'/'15m' -> 'intraday_fast', '30m'/'1h'/'2h' -> 'intraday_slow', '4h'/'1d'/daily+ -> 'swing'.
    """
    try:
        raw = str(base_timeframe if base_timeframe is not None else "").strip().lower()
        if not raw:
            return "unknown"
        i = 0
        while i < len(raw) and raw[i].isdigit():
            i += 1
        if i == 0:
            return "unknown"
        value = int(raw[:i])
        unit = raw[i:].strip()
        if value <= 0:
            return "unknown"
        if unit in {"m", "min", "mins", "minute", "minutes"}:
            minutes = value
        elif unit in {"h", "hr", "hrs", "hour", "hours"}:
            minutes = value * 60
        elif unit in {"d", "day", "days"}:
            minutes = value * 1440
        else:
            return "unknown"
        if minutes <= 3:
            return "scalp"
        elif minutes <= 15:
            return "intraday_fast"
        elif minutes <= 120:
            return "intraday_slow"
        else:
            return "swing"
    except Exception:
        return "unknown"


def session_window_class(best_session) -> str:
    """Normalize winners.best_session into a planning-key class.

    Returns uppercased best_session when it is a known SESSION_GRID_TIMES key (RTH, NY_EXT,
    LONDON, OVERLAP, ASIA, GLOBEX), 'unscored' when None/empty, and 'other' for any
    unrecognized non-empty value (defensive — never raise on unexpected data).
    """
    try:
        raw = str(best_session if best_session is not None else "").strip().upper()
        if not raw:
            return "unscored"
        if raw in {"RTH", "NY_EXT", "LONDON", "OVERLAP", "ASIA", "GLOBEX"}:
            return raw
        return "other"
    except Exception:
        return "unscored"


def derive_planning_key(instrument_id, contract_size, strategy_type, slippage_tier, sl_ticks, base_timeframe, best_session) -> str:
    """Wide bench-roster planning key (issue #961).

    Extends derive_archetype_key with timeframe + session considerations. Reuses
    instrument_root/contract_scale/entry_mechanic_class/bracket_band for the first 4 segments
    so results stay consistent with derive_archetype_key, then appends timeframe_class and
    session_window_class. Format:
    f"{instrument_root}|{contract_scale}|{entry_mechanic}|{bracket_band}|{timeframe_class}|{session_class}"
    Must never raise — falls back to 'UNKNOWN|standard|type:unknown|unknown|unknown|unscored'.
    """
    try:
        return (
            f"{instrument_root(instrument_id)}|"
            f"{contract_scale(contract_size)}|"
            f"{entry_mechanic_class(strategy_type, slippage_tier)}|"
            f"{bracket_band(sl_ticks)}|"
            f"{timeframe_class(base_timeframe)}|"
            f"{session_window_class(best_session)}"
        )
    except Exception:
        return "UNKNOWN|standard|type:unknown|unknown|unknown|unscored"


def merge_lifetime_contributors(current, lifetime_pairs):
    """Merge current and immutable-ledger evidence without losing current proof."""
    try:
        merged = {}

        def pair_key(item):
            seat_id = item.get("id", item.get("seat_id"))
            winner_id = item.get("winner_id", "")
            return (seat_id, str(winner_id) if winner_id is not None else "")

        for current_row in current or []:
            if not isinstance(current_row, dict):
                raise TypeError("current contributor is not a dict")
            key = pair_key(current_row)
            merged[key] = {
                "id": key[0], "seat_id": key[0], "winner_id": current_row.get("winner_id", ""),
                "matched": _safe_int(current_row.get("matched")),
                "t0": _safe_int(current_row.get("t0")),
                "t1": _safe_int(current_row.get("t1")),
                "t2": _safe_int(current_row.get("t2")),
                "regimes": _safe_int(current_row.get("regimes")),
                # #1517: carried as a decoded SET, not the encoded text, so the merge below
                # can union across the current row and every ledger row for the same pair.
                "regime_labels": decode_regime_labels(current_row.get("regime_labels")),
                "execution_status": current_row.get("execution_status"),
                "inherited_status": current_row.get("inherited_status"),
                "_current": True,
            }
        for lifetime_row in lifetime_pairs or []:
            if not isinstance(lifetime_row, dict):
                raise TypeError("lifetime contributor is not a dict")
            key = (lifetime_row.get("live_strategy_id"), str(lifetime_row.get("winner_id"))
                   if lifetime_row.get("winner_id") is not None else "")
            row = merged.get(key)
            if row is None:
                row = {
                    "id": key[0], "seat_id": key[0], "winner_id": lifetime_row.get("winner_id", ""),
                    "matched": 0, "t0": 0, "t1": 0, "t2": 0, "regimes": 0,
                    "regime_labels": set(),
                    "execution_status": "verifying",
                    "inherited_status": "inherited_from_archetype"
                    if lifetime_row.get("is_inherited") else None,
                    "_current": False,
                }
                merged[key] = row
            for field in ("matched", "t0", "t1", "t2", "regimes"):
                row[field] = max(_safe_int(row.get(field)), _safe_int(lifetime_row.get(field)))
            # #1517: labels UNION rather than max — the ledger is append-only, so a pair's
            # historical rows each recorded the labels its own evidence window spanned, and the
            # pair's true lifetime coverage is their union. Union is monotone, matching the
            # max() semantics used for the counted fields above.
            row["regime_labels"] = decode_regime_labels(row.get("regime_labels")) | \
                decode_regime_labels(lifetime_row.get("regime_labels"))
            if lifetime_row.get("ever_verified") or row.get("execution_status") == "execution_verified":
                row["execution_status"] = "execution_verified"
        for row in merged.values():
            row.pop("_current", None)
        return list(merged.values())
    except Exception:
        return list(current or [])


def pool_archetype_evidence(contributors) -> dict:
    """Pool persisted per-seat evidence for one archetype.

    Pooled sessions are intentionally omitted in shadow phase because no persisted
    per-seat sessions count exists; breadth is covered by at least M distinct seats
    plus each seat's own soak precondition.

    Every pooled dimension is derived from CONTRIBUTOR evidence only. The removed
    `lifetime_regimes` floor (#1326) is documented at `_load_lifetime_evidence`.
    """
    try:
        rows = contributors or []
        eligible = [c for c in rows if _safe_int(c.get("matched") if isinstance(c, dict) else None) > 0]
        pooled_matched = sum(_safe_int(c.get("matched")) for c in eligible)
        pooled_t0 = sum(_safe_int(c.get("t0")) for c in eligible)
        pooled_t1 = sum(_safe_int(c.get("t1")) for c in eligible)
        pooled_t2 = sum(_safe_int(c.get("t2")) for c in eligible)
        distinct_seats = len(eligible)
        # #1517: pooled regime coverage is the UNION of the eligible contributors' regime
        # LABEL SETS, floored by the legacy max-of-counts.
        #
        # Before this, `pooled_regimes` was only `max(per-seat counts)` — a max can never
        # exceed its largest input, so "pooled regimes >= 2" was mathematically identical to
        # "some SINGLE contributing seat spans >= 2 regimes". That re-imposed at the archetype
        # layer exactly the seat-level requirement #1174 demoted to a diagnostic ("a single seat
        # need not span N regimes to have FAITHFUL execution"). Two seats whose evidence windows
        # sat in a quiet and a volatile stretch respectively genuinely span 2 regimes; the old
        # computation reported 1.
        #
        # Keeping max() as a FLOOR makes the correction provably monotone: any single seat's
        # label set is a subset of the union, and pre-#1517 evidence carries no labels at all
        # (contributing zero union members), so this can only ever RAISE pooled_regimes. No
        # already-granted certificate can regress, and the gate does not loosen retroactively —
        # it becomes correct as labelled evidence lands.
        #
        # Union is taken over `eligible` (matched > 0) only, matching every other pooled
        # dimension's eligibility filter: a seat with no matched trades contributed no
        # real-signal evidence and must not contribute regime breadth either.
        pooled_regime_labels = set()
        for contributor in eligible:
            if isinstance(contributor, dict):
                pooled_regime_labels |= decode_regime_labels(contributor.get("regime_labels"))
        pooled_regimes = max(
            max((_safe_int(c.get("regimes")) for c in eligible), default=0),
            len(pooled_regime_labels),
        )
        # Check t0 over ALL contributors, not just the matched>0 `eligible` set (code-reviewer
        # hardening): a future producer that records t0>0 with matched==0 must still block the
        # pooled verdict — "no fatal hides in a pooled average" cannot depend on the eligibility
        # filter. (Canonical execution_verify increments t0 only alongside matched, so this is
        # defensive against producer drift, not a current leak.) Still require >=1 eligible seat.
        any_contributor_t0 = any(
            _safe_int(c.get("t0") if isinstance(c, dict) else None) > 0 for c in rows
        )
        every_contributor_t0_zero = (not any_contributor_t0) and bool(eligible)
        pooled_t1_rate = (pooled_t1 / pooled_matched) if pooled_matched > 0 else 0.0
        # #736: count contributors whose persisted per-seat verdict is the
        # 'execution_verified' literal set by execution_verify.decide_execution_verdict
        # (scripts/execution_verify.py:807/814). This realized-P&L dimension replaces the
        # abandoned pooled_t1_rate>=0.90 gate; pooled_t1_rate is retained below as a
        # recorded diagnostic only.
        # Inherited descendants cannot become evidence for their own source
        # verdict. Requiring independent anchors prevents circular authorization
        # after the original verified seats disappear.
        verified_seats = sum(
            1
            for c in eligible
            if (str(c.get("execution_status")) if isinstance(c, dict) else None)
            == "execution_verified"
            and (str(c.get("inherited_status")) if isinstance(c, dict) else None)
            != "inherited_from_archetype"
        )

        checks = [
            (pooled_matched >= ARCHETYPE_MIN_MATCHED, f"pooled matched {pooled_matched} >= {ARCHETYPE_MIN_MATCHED}"),
            (pooled_regimes >= ARCHETYPE_MIN_REGIMES, f"pooled regimes {pooled_regimes} >= {ARCHETYPE_MIN_REGIMES}"),
            (distinct_seats >= MIN_DISTINCT_SEATS_M, f"distinct seats {distinct_seats} >= {MIN_DISTINCT_SEATS_M}"),
            (every_contributor_t0_zero, "every contributor t0==0"),
            (verified_seats >= MIN_DISTINCT_SEATS_M, f"verified seats {verified_seats} >= {MIN_DISTINCT_SEATS_M} (#736 execution_verified)"),
        ]
        status = "archetype_verified" if all(ok for ok, _ in checks) else "archetype_unverified"
        if status == "archetype_verified":
            reason = "archetype verified: " + "; ".join(text for _, text in checks)
        else:
            failed = [text for ok, text in checks if not ok]
            reason = "archetype unverified: " + "; ".join(failed)

        return {
            "pooled_matched": pooled_matched,
            "pooled_t0": pooled_t0,
            "pooled_t1": pooled_t1,
            "pooled_t2": pooled_t2,
            "pooled_regimes": pooled_regimes,
            # Diagnostic only — the identities behind the count, so an operator reading a
            # verdict can see WHICH regimes the pooled evidence spans, not just how many.
            "pooled_regime_labels": encode_regime_labels(pooled_regime_labels),
            "distinct_seats": distinct_seats,
            "every_contributor_t0_zero": every_contributor_t0_zero,
            "pooled_t1_rate": pooled_t1_rate,
            "verified_seats": verified_seats,
            "status": status,
            "reason": reason,
        }
    except Exception as exc:
        return {
            "pooled_matched": 0,
            "pooled_t0": 0,
            "pooled_t1": 0,
            "pooled_t2": 0,
            "pooled_regimes": 0,
            "pooled_regime_labels": None,
            "distinct_seats": 0,
            "every_contributor_t0_zero": False,
            "pooled_t1_rate": 0.0,
            "verified_seats": 0,
            "status": "archetype_unverified",
            "reason": f"archetype unverified: pooling error {exc}",
        }


def decide_inheritance(seat, archetype_status, gold_gated):
    # gold_gated is retained as an observability input (the caller still records it on the
    # shadow row) but NO LONGER blocks inheritance: the gold .v.0-mark realized-fill bug
    # (#473) shipped + deployed 2026-06-08, and the residual #472 is unrealized-only —
    # open-position marks across session boundaries — which does not touch the closed
    # round-trip fills this verifier measures via nt_executions ground truth. Gold execution
    # fidelity is now trustworthy for pooling, so gold seats run the normal inheritance logic.
    try:
        own_t0 = _safe_int(seat.get("t0") if isinstance(seat, dict) else None)
        if own_t0 > 0:
            return ("not_inherited", "per-seat t0>0 fatal — never waived")
        if archetype_status != "archetype_verified":
            return ("not_inherited", "archetype not verified")
        edge_status = seat.get("edge_status") if isinstance(seat, dict) else None
        if edge_status != "edge_validated":
            return ("not_inherited", "seat winner not edge_validated")
        execution_status = seat.get("execution_status") if isinstance(seat, dict) else None
        if execution_status == "pending":
            return ("inherit_pending", "seat has not entered execution verification")
        if execution_status != "verifying":
            return ("not_inherited", f"seat status {execution_status} not an inheritance candidate")
        own_regimes = _safe_int(seat.get("regimes") if isinstance(seat, dict) else None)
        own_matched = _safe_int(seat.get("matched") if isinstance(seat, dict) else None)
        if own_regimes < INHERIT_MIN_REGIMES:
            return (
                "inherit_pending",
                f"own regimes {own_regimes} < {INHERIT_MIN_REGIMES} (per-seat regime floor)",
            )
        elif own_matched < INHERIT_MIN_MATCHED:
            return ("inherit_pending", f"own matched {own_matched} < {INHERIT_MIN_MATCHED}")
        else:
            return (
                "inherit_execution_verified",
                f"would inherit: own matched {own_matched}, t0=0, archetype verified",
            )
    except Exception as exc:
        return ("not_inherited", f"inheritance decision error: {exc}")


def decide_demotion(seat, pnl_gap_threshold=DEMOTE_PNL_GAP_THRESHOLD):
    try:
        own_t0 = _safe_int(seat.get("t0") if isinstance(seat, dict) else None)
        if own_t0 > 0:
            return ("quarantined", f"t0={own_t0}>0 fatal fill-timing divergence")
        if "archetype_status" in seat and seat.get("archetype_status") != "archetype_verified":
            return ("verifying", "source archetype is no longer verified")
        pnl_gap = seat.get("pnl_gap") if isinstance(seat, dict) else None
        if pnl_gap is not None and float(pnl_gap) <= pnl_gap_threshold:
            return (
                "verifying",
                f"pnl_gap {float(pnl_gap):.4f} <= {pnl_gap_threshold} P&L-gap breach",
            )
        return (None, "no divergence")
    except Exception as exc:
        return (None, f"decide_demotion error: {exc}")


def divergent_contributors(contributors):
    """#1326 fresh-divergence evidence: a contributor carrying a fatal t0 or a failed seat status.

    Extracted pure (#1521) so the certificate-latch decision can be exercised by a behavioural
    test instead of asserted by grepping this file's source.
    """
    return [
        c for c in contributors
        if _safe_int(c.get("seat_t0")) > 0
        or str(c.get("seat_execution_status") or "") in DIVERGENCE_STATUSES
    ]


def decide_certificate_latch(pre_ever_certified, lifecycle, pooled_status, pooled_reason, divergent):
    """#1326 certificate-durability decision, extracted pure for #1521.

    Returns ``(outcome, lifecycle, status, reason)`` where ``outcome`` is ``"latched"``,
    ``"diverged"``, or ``None`` when the certificate state is untouched. Only a key that was
    ALREADY certified and whose live pooled gate now fails is eligible: absent fresh divergence
    the certificate latches (certification is durable), and with fresh divergence it de-certifies.

    **This deliberately does NOT feed `decide_inheritance` (#1521).** The two gates answer
    different questions and are kept apart on purpose:

    - the latch asks *"may this archetype KEEP a certificate it already earned?"* — durable, and
      only positive divergence evidence revokes it;
    - `decide_inheritance` asks *"may a NEW seat skip its own execution proof?"* — which grants
      execution-verified status without full per-seat evidence, so it is answered against the
      CURRENT pooled gate, never against a historical latch.

    The consequence is intentional and fail-closed: a latched-but-ungated archetype keeps its
    certificate while new same-archetype candidates land ``not_inherited``. That is a withheld
    promotion, never a false one. `test_certificate_latch_and_inheritance_deliberately_diverge`
    pins the divergence so it stays a decision rather than an accident.
    """
    if pre_ever_certified and lifecycle != "certified":
        if not divergent:
            return (
                "latched",
                "certified",
                "archetype_verified",
                "latched: #1326 certification is durable — no new divergence evidence "
                "(no contributor with t0>0 or exec_failed/quarantined). "
                "Current pooled gate result retained for audit: " + pooled_reason,
            )
        return (
            "diverged",
            lifecycle,
            pooled_status,
            "de-certified on new divergence evidence: "
            + "; ".join(
                f"seat {c.get('live_strategy_id')} winner {c.get('winner_id')} "
                f"status={c.get('seat_execution_status')} t0={_safe_int(c.get('seat_t0'))}"
                for c in divergent
            )
            + " | " + pooled_reason,
        )
    return (None, lifecycle, pooled_status, pooled_reason)


def _params_from_row(row):
    try:
        params = _row_get(row, "parameters")
        if isinstance(params, dict):
            return params
        if params is None:
            return {}
        return json.loads(params)
    except Exception:
        return {}


_slippage_resolve_warned = False


def _resolve_slippage_tier(strategy_type_id):
    global _slippage_resolve_warned
    try:
        from src.strategies import get_strategy

        return getattr(get_strategy(strategy_type_id), "slippage_tier", "standard") or "standard"
    except Exception as exc:
        # Fail-safe to "standard", but surface it ONCE (SFH MED): a broken strategy registry
        # would silently mislabel every seat's entry_mechanic and collapse the archetype keyspace
        # this phase exists to calibrate. Warn-once avoids per-seat stderr spam.
        if not _slippage_resolve_warned:
            print(
                f"WARN: archetype_verify could not resolve slippage_tier via get_strategy "
                f"(falling back to 'standard' for all such seats; entry_mechanic may be "
                f"mislabeled): {exc}",
                file=sys.stderr,
            )
            _slippage_resolve_warned = True
        return "standard"


def _load_seats(db, args):
    from sqlalchemy import text

    params = {}
    # Live verdicts must be anchored in seats that are still actively monitored.
    # Disabled historical rows remain in the shadow ledger but cannot refresh an
    # archetype authorization after the execution stack or market changes.
    where = ["ls.role = 'bench'", "ls.is_enabled = true"]
    if args.strategy_id is not None:
        where.append("ls.id = :strategy_id")
        params["strategy_id"] = args.strategy_id
    limit_clause = ""
    if args.limit is not None:
        limit_clause = " LIMIT :limit"
        params["limit"] = args.limit
    # Archetype evidence governs bench admission. Once a seat is role='live', its own
    # continuous L3 monitor is authoritative instead of changing bench composition.
    return db.execute(
        text(
            "SELECT ls.id, ls.execution_status, ls.inherited_status, ls.contract_size, ls.winner_id, "
            "w.edge_status, w.strategy_type_id, w.instrument_id, w.parameters, "
            "ls.matched_trades, ls.t0_count, ls.t1_count, ls.t2_count, "
            "ls.regime_buckets_covered, ls.regime_buckets_seen, ls.last_signal_time "
            "FROM live_strategies ls "
            "JOIN winners w ON ls.winner_id = w.id "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY ls.id" + limit_clause
        ),
        params,
    ).fetchall()


def _load_lifetime_evidence(db, args):
    """Load fingerprint-scoped, append-only evidence for lifetime archetype pooling.

    Returns per-archetype PAIR evidence only. #1326 additionally returned a key-level
    `regimes` floor computed as `MAX(archetype_shadow_verdicts.pooled_regimes)`, which
    `pool_archetype_evidence` applied under its own union. That floor was removed because
    it was a closed feedback loop, not evidence:

      pool_archetype_evidence() publishes pooled_regimes
        -> _insert_shadow_rows writes it to archetype_shadow_verdicts.pooled_regimes
        -> this loader reads it back as the next run's floor
        -> pool_archetype_evidence() republishes at least that value

    Because the floor was a `max()` over the same column the function had written, once a
    value was reached it re-fed itself every run and was monotone non-decreasing and
    INDEPENDENT OF THE UNDERLYING EVIDENCE. It could not fall back when the evidence was
    later corrected away — which is exactly what #1516 (per-instrument regime calibration)
    and #1517 (measured-labels-only union) were built to do. Both corrections were
    silently un-appliable to any archetype that had already ratcheted.

    Two independent leaks, both closed by the removal:

    1. Provenance. `pooled_regimes` is a DERIVED VERDICT, not a measurement. Re-importing
       it means the gate is satisfied by a number whose contributing evidence can no
       longer be inspected, re-classified, or invalidated.
    2. Eligibility. The floor was keyed per ARCHETYPE, so it bypassed the `matched > 0`
       filter that every other pooled dimension applies. A seat with no real-signal
       evidence must not donate regime breadth (pinned by
       test_pooled_regimes_union_excludes_zero_matched_and_degraded_seats); the key-level
       floor was the one path around that rule.

    #1326's actual intent — a rotated-out seat keeps donating its evidence — is unaffected
    and is served by the PAIR path below: every ledger pair is merged into the contributor
    set by merge_lifetime_contributors, so its persisted `seat_regimes` count and (since
    #1517) its `seat_regime_labels` set are pooled under the normal eligibility filter.
    The floor was redundant for legitimate evidence and load-bearing only for the ratchet.
    """
    try:
        from sqlalchemy import text

        params = {}
        where = ""
        if args.strategy_id is not None:
            where = " WHERE sv.live_strategy_id = :strategy_id"
            params["strategy_id"] = args.strategy_id
        # MAX over a 0/1 CASE, NOT BOOL_OR: identical semantics, and it parses on both
        # PostgreSQL (prod) and SQLite (the hermetic DB-path tests) with one query text.
        # A dialect sniff via db.bind was deliberately rejected — Session.bind is a property
        # that can raise, and any raise inside this function is swallowed by the except below
        # into a WARN + empty result, silently disabling lifetime evidence in production.
        bool_or = "MAX(CASE WHEN {condition} THEN 1 ELSE 0 END)"
        ever_verified = bool_or.format(condition="sv.seat_execution_status = 'execution_verified'")
        is_inherited = bool_or.format(
            condition="COALESCE(ls.inherited_status, '') = 'inherited_from_archetype'"
        )
        result = db.execute(text(
            "SELECT sv.archetype_key, sv.live_strategy_id, "
            "COALESCE(CAST(sv.winner_id AS text), '') AS winner_key, "
            "sv.execution_fingerprint AS fingerprint, "
            "MAX(COALESCE(sv.seat_matched, 0)) AS matched, "
            "MAX(COALESCE(sv.seat_t0, 0)) AS t0, "
            "MAX(COALESCE(sv.seat_t1, 0)) AS t1, "
            "MAX(COALESCE(sv.seat_t2, 0)) AS t2, "
            "MAX(COALESCE(sv.seat_regimes, 0)) AS seat_regimes, "
            # #1517: seat_regime_labels joins the GROUP BY key rather than being aggregated.
            # There is no dialect-portable set-union aggregate (string_agg vs group_concat),
            # and the dialect sniff was rejected for the reason stated above, so the label
            # column is grouped instead and the Python reducer below unions the resulting
            # per-label-string rows. Every counted field is reduced with max() across all rows
            # for the same pair, so the finer grouping leaves those values bit-identical.
            "COALESCE(sv.seat_regime_labels, '') AS seat_regime_labels, "
            f"{ever_verified} AS ever_verified, {is_inherited} AS is_inherited "
            "FROM archetype_shadow_verdicts sv "
            "LEFT JOIN live_strategies ls ON ls.id = sv.live_strategy_id" + where + " "
            "GROUP BY 1, 2, 3, 4, sv.seat_regime_labels"
        ), params).mappings().all()
        lifetime = {}
        for source in result:
            key = _row_get(source, "archetype_key")
            if not key:
                continue
            fingerprint = _row_get(source, "fingerprint")
            if fingerprint is not None and fingerprint != derive_execution_fingerprint(key):
                continue
            entry = lifetime.setdefault(key, {"pairs": {}})
            pair_key = (_row_get(source, "live_strategy_id"), _row_get(source, "winner_key", ""))
            pair = entry["pairs"].setdefault(pair_key, {
                "live_strategy_id": pair_key[0], "winner_id": pair_key[1],
                "matched": 0, "t0": 0, "t1": 0, "t2": 0, "regimes": 0,
                "regime_labels": set(),
                "ever_verified": False, "is_inherited": False,
            })
            for field, source_field in (
                ("matched", "matched"), ("t0", "t0"), ("t1", "t1"),
                ("t2", "t2"), ("regimes", "seat_regimes"),
            ):
                pair[field] = max(_safe_int(pair[field]), _safe_int(_row_get(source, source_field)))
            # #1517: union the label sets this pair recorded across every ledger run.
            pair["regime_labels"] = decode_regime_labels(pair.get("regime_labels")) | \
                decode_regime_labels(_row_get(source, "seat_regime_labels"))
            pair["ever_verified"] = pair["ever_verified"] or bool(_row_get(source, "ever_verified"))
            pair["is_inherited"] = pair["is_inherited"] or bool(_row_get(source, "is_inherited"))
        return {
            key: {"pairs": list(entry["pairs"].values())}
            for key, entry in lifetime.items()
        }
    except Exception as exc:
        print(
            "WARN: archetype_verify lifetime-evidence load failed; falling back to current-run "
            f"evidence only: {exc}"
        )
        return {}


def _load_inherited_verified_seats(db, args):
    """Load inherited bench admissions still governed by their source verdict.

    After role promotion to live, the seat's own continuous L3 monitor supersedes
    admission-time archetype proof; inherited_status remains audit provenance.
    """
    from sqlalchemy import text

    params = {}
    where = [
        "ls.role = 'bench'",
        "ls.execution_status = 'execution_verified'",
        "ls.inherited_status = 'inherited_from_archetype'",
    ]
    if args.strategy_id is not None:
        where.append("ls.id = :strategy_id")
        params["strategy_id"] = args.strategy_id
    limit_clause = ""
    if args.limit is not None:
        limit_clause = " LIMIT :limit"
        params["limit"] = args.limit
    return db.execute(
        text(
            "SELECT ls.id, ls.winner_id, ls.t0_count, ls.pnl_gap, "
            "COALESCE(av.status, 'archetype_unverified') AS archetype_status "
            "FROM live_strategies ls "
            "LEFT JOIN archetype_verdicts av ON av.archetype_key = ls.archetype_key "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY ls.id" + limit_clause
        ),
        params,
    ).fetchall()


def apply_inherited_demotions(db, seats, *, dry_run, armed):
    from sqlalchemy import text

    counts = {
        "demoted": 0,
        "deferred": 0,
        "skipped": 0,
        "observed": 0,
        "healthy": 0,
        "write_failures": 0,
    }
    for seat in seats or []:
        sid = _row_get(seat, "id")
        t0 = _safe_int(_row_get(seat, "t0_count"))
        pnl_gap = _row_get(seat, "pnl_gap")
        target, reason = decide_demotion({
            "t0": t0,
            "pnl_gap": pnl_gap,
            "archetype_status": _row_get(seat, "archetype_status"),
        })
        if target is None:
            counts["healthy"] += 1
        elif armed and not dry_run:
            try:
                row = db.execute(
                    text(
                        "SELECT id, demoted, reason FROM demote_inherited_bench_strategy("
                        ":id,:ts,:vd,:rs,:t0,:pg,:actor)"
                    ),
                    {
                        "id": sid,
                        "ts": target,
                        "vd": target,
                        "rs": reason,
                        "t0": t0,
                        "pg": pnl_gap,
                        "actor": "archetype_verify_demotion",
                    },
                ).fetchone()
                db.commit()
                result_reason = row[2] if row is not None else "no-op"
                if row is not None and row[1]:
                    counts["demoted"] += 1
                    print(f"DEMOTE seat {sid}: {result_reason} (target={target})")
                elif "deferred" in str(result_reason).lower():
                    counts["deferred"] += 1
                    print(f"DEMOTE DEFER seat {sid}: {result_reason}")
                else:
                    counts["skipped"] += 1
                    print(f"DEMOTE SKIP seat {sid}: {result_reason}")
            except Exception as exc:
                try:
                    db.rollback()
                except Exception:
                    pass
                counts["write_failures"] += 1
                print(f"⚠ archetype_verify demote failed for seat {sid} — rolled back: {exc}")
        else:
            counts["observed"] += 1
            print(f"DEMOTE OBSERVE seat {sid}: would demote to {target} ({reason})")
    return counts


def should_alarm_on_skips(loaded, skipped, threshold=SKIP_ALARM_FRACTION):
    """Whether a run that skipped `skipped` of `loaded` seats is a systemic failure.

    Pure (testable). A 0-seat run is not an alarm (handled by the WARN path); any run where
    the skip fraction meets/exceeds `threshold` is — a silent mass-skip must never report a
    healthy SUMMARY + exit 0 (silent-failure-hunter HIGH; mirrors execution_verify #512).
    """
    try:
        loaded = int(loaded)
        skipped = int(skipped)
    except Exception:
        return True
    if loaded <= 0:
        return False
    return (skipped / loaded) >= threshold


def _build_shadow_rows(seats, lifetime_by_key=None):
    seat_records = []
    groups = defaultdict(list)
    skipped = 0
    for seat in seats:
        try:
            params = _params_from_row(seat)
            sl_ticks = params.get("sl_ticks")
            strategy_type_id = _row_get(seat, "strategy_type_id")
            instrument_id = _row_get(seat, "instrument_id")
            contract_size_value = _row_get(seat, "contract_size")
            slippage_tier = _resolve_slippage_tier(strategy_type_id)
            root = instrument_root(instrument_id)
            scale = contract_scale(contract_size_value)
            entry_class = entry_mechanic_class(strategy_type_id, slippage_tier)
            band = bracket_band(sl_ticks)
            key = derive_archetype_key(instrument_id, contract_size_value, strategy_type_id, slippage_tier, sl_ticks)
            matched = _safe_int(_row_get(seat, "matched_trades"))
            t0 = _safe_int(_row_get(seat, "t0_count"))
            t1 = _safe_int(_row_get(seat, "t1_count"))
            t2 = _safe_int(_row_get(seat, "t2_count"))
            regimes = _safe_int(_row_get(seat, "regime_buckets_covered"))
            regime_labels = decode_regime_labels(_row_get(seat, "regime_buckets_seen"))
            seat_record = {
                "id": _row_get(seat, "id"),
                "winner_id": _row_get(seat, "winner_id"),
                "execution_status": _row_get(seat, "execution_status"),
                "inherited_status": _row_get(seat, "inherited_status"),
                "edge_status": _row_get(seat, "edge_status"),
                "instrument_root": root,
                "entry_mechanic": entry_class,
                "bracket_band": band,
                "contract_scale": scale,
                "archetype_key": key,
                "matched": matched,
                "t0": t0,
                "t1": t1,
                "t2": t2,
                "regimes": regimes,
                "regime_labels": regime_labels,
                "last_signal_time": _row_get(seat, "last_signal_time"),
            }
            seat_records.append(seat_record)
            groups[key].append(seat_record)
        except Exception as exc:
            skipped += 1
            print(f"WARN: archetype_verify skipped seat after row error: {exc}")

    pooled_by_key = {}
    for key in set(groups) | set(lifetime_by_key or {}):
        try:
            lifetime = (lifetime_by_key or {}).get(key) or {}
            merged = merge_lifetime_contributors(groups.get(key, []), lifetime.get("pairs", []))
            pooled_by_key[key] = pool_archetype_evidence(merged)
        except Exception as exc:
            print(f"WARN: archetype_verify lifetime pooling failed for {key}; using current-run evidence: {exc}")
            pooled_by_key[key] = pool_archetype_evidence(groups.get(key, []))
    rows = []
    for seat in seat_records:
        try:
            pooled = pooled_by_key.get(seat["archetype_key"], pool_archetype_evidence([]))
            gold_gated = seat["instrument_root"] in GOLD_GATED_ROOTS
            # #1521: `pooled["status"]` here is the PRE-LATCH gate result — the #1326 certificate
            # latch runs later, in _persist_live_archetype_state, and can restore
            # "archetype_verified" for a durably-certified key whose live gate now fails. Passing
            # the pre-latch status is DELIBERATE, not an ordering accident: inheritance grants a
            # new seat execution-verified status without its own full proof, so it is gated on
            # CURRENT pooled evidence rather than on a historical certificate. The divergence is
            # fail-closed (a withheld promotion, never a false one) and is pinned by
            # test_certificate_latch_and_inheritance_deliberately_diverge.
            inherited_status, inherit_reason = decide_inheritance(seat, pooled.get("status"), gold_gated)
            seat_matched = _safe_int(seat.get("matched"))
            seat_t1_rate = (_safe_int(seat.get("t1")) / seat_matched) if seat_matched > 0 else 0.0
            rows.append(
                {
                    "archetype_key": seat["archetype_key"],
                    "key_schema_version": ARCHETYPE_KEY_SCHEMA_VERSION,
                    "execution_fingerprint": derive_execution_fingerprint(seat["archetype_key"]),
                    "fingerprint_schema_version": EXECUTION_FINGERPRINT_SCHEMA_VERSION,
                    "live_strategy_id": seat["id"],
                    "winner_id": seat["winner_id"],
                    "instrument_root": seat["instrument_root"],
                    "entry_mechanic": seat["entry_mechanic"],
                    "bracket_band": seat["bracket_band"],
                    "contract_scale": seat["contract_scale"],
                    "pooled_matched": pooled["pooled_matched"],
                    "pooled_t0": pooled["pooled_t0"],
                    "pooled_t1": pooled["pooled_t1"],
                    "pooled_t2": pooled["pooled_t2"],
                    "pooled_regimes": pooled["pooled_regimes"],
                    "distinct_seats": pooled["distinct_seats"],
                    # #1517: the seat's own label identities, persisted into the append-only
                    # ledger so a rotated-out seat's regime evidence survives its row being
                    # disabled — the whole point of the lifetime ledger (#1326). Without this,
                    # _load_lifetime_evidence could union nothing across rotation.
                    "seat_regime_labels": encode_regime_labels(seat.get("regime_labels")),
                    "pooled_t1_rate": pooled["pooled_t1_rate"],
                    "archetype_status": pooled["status"],
                    "seat_matched": seat_matched,
                    "seat_t0": _safe_int(seat.get("t0")),
                    "seat_t1": _safe_int(seat.get("t1")),
                    "seat_t2": _safe_int(seat.get("t2")),
                    "seat_regimes": _safe_int(seat.get("regimes")),
                    "seat_t1_rate": seat_t1_rate,
                    "seat_execution_status": seat["execution_status"],
                    "seat_edge_status": seat["edge_status"],
                    "inherited_status": inherited_status,
                    "inherit_reason": inherit_reason,
                    "gold_gated": gold_gated,
                    "soak_outcome": seat["execution_status"],
                    "last_signal_time": seat["last_signal_time"],
                }
            )
        except Exception as exc:
            skipped += 1
            print(f"WARN: archetype_verify skipped seat {seat.get('id')} after decision error: {exc}")
    return rows, pooled_by_key, skipped


def _insert_shadow_rows(db, rows, run_at=None):
    from sqlalchemy import text

    run_at = run_at or datetime.utcnow()
    stmt = text(
        "INSERT INTO archetype_shadow_verdicts ("
        "run_at, archetype_key, key_schema_version, execution_fingerprint, fingerprint_schema_version, "
        "live_strategy_id, winner_id, instrument_root, entry_mechanic, bracket_band, contract_scale, "
        "pooled_matched, pooled_t0, pooled_t1, pooled_t2, pooled_regimes, distinct_seats, pooled_t1_rate, "
        "archetype_status, seat_matched, seat_t0, seat_t1, seat_t2, seat_regimes, seat_t1_rate, seat_execution_status, "
        "seat_edge_status, inherited_status, inherit_reason, gold_gated, soak_outcome, "
        "seat_regime_labels"
        ") VALUES ("
        ":run_at, :archetype_key, :key_schema_version, :execution_fingerprint, :fingerprint_schema_version, "
        ":live_strategy_id, :winner_id, :instrument_root, :entry_mechanic, :bracket_band, :contract_scale, "
        ":pooled_matched, :pooled_t0, :pooled_t1, :pooled_t2, :pooled_regimes, :distinct_seats, :pooled_t1_rate, "
        ":archetype_status, :seat_matched, :seat_t0, :seat_t1, :seat_t2, :seat_regimes, :seat_t1_rate, :seat_execution_status, "
        ":seat_edge_status, :inherited_status, :inherit_reason, :gold_gated, :soak_outcome, "
        ":seat_regime_labels"
        ")"
    )
    for row in rows:
        db.execute(stmt, {**row, "run_at": run_at})


def _persist_live_archetype_state(db, rows, pooled_by_key, run_at):
    """Publish current verdicts/metadata without changing execution_status."""
    from sqlalchemy import text

    counts = {"latched": 0, "diverged": 0, "reopened": 0}
    # This function is invoked only after main() proves a complete unscoped
    # producer snapshot. Scoped/partial runs never call it. Missing keys must stop
    # authorizing inheritance, but their immutable certificate events remain history.
    # #1326: an absence of evidence is not evidence of divergence. Lifetime pooling
    # normally keeps historical keys present; this exemption is the belt-and-suspenders leg.
    db.execute(text(
        "UPDATE archetype_verdicts av SET status='archetype_unverified', lifecycle_status='certifying', "
        "reason='stale: absent from current complete producer run', updated_at=now() "
        "WHERE av.source_run_at IS DISTINCT FROM :run_at "
        "AND NOT EXISTS (SELECT 1 FROM archetype_certificates c "
        "JOIN archetype_certificate_events e ON e.certificate_id = c.id "
        "WHERE c.archetype_key = av.archetype_key "
        "AND c.execution_fingerprint = av.execution_fingerprint "
        "AND c.key_schema_version = av.key_schema_version "
        "AND c.fingerprint_schema_version = av.fingerprint_schema_version "
        "AND e.resulting_lifecycle = 'certified')"
    ), {"run_at": run_at})

    upsert = text(
        "INSERT INTO archetype_verdicts ("
        "archetype_key,status,pooled_matched,pooled_t0,pooled_regimes,distinct_seats,"
        "verified_seats,every_contributor_t0_zero,source_run_at,reason,updated_at,"
        "key_schema_version,fingerprint_schema_version,execution_fingerprint,lifecycle_status,"
        "source_verifier_run_id,source_config_version,source_threshold_version,"
        "contributing_seat_ids,contributing_winner_ids,first_observed_at,last_observed_at,last_real_signal_at,latched_at"
        ") VALUES ("
        ":key,:status,:matched,:t0,:regimes,:seats,:verified,:every_t0,:run_at,:reason,now(),"
        ":key_schema,:fp_schema,:fingerprint,:lifecycle,:run_id,:config_version,:threshold_version,"
        ":seat_ids,:winner_ids,now(),now(),:last_real_signal,:latched_at"
        ") ON CONFLICT (archetype_key) DO UPDATE SET "
        "status=EXCLUDED.status, pooled_matched=EXCLUDED.pooled_matched, "
        "pooled_t0=EXCLUDED.pooled_t0, pooled_regimes=EXCLUDED.pooled_regimes, "
        "distinct_seats=EXCLUDED.distinct_seats, verified_seats=EXCLUDED.verified_seats, "
        "every_contributor_t0_zero=EXCLUDED.every_contributor_t0_zero, "
        "source_run_at=EXCLUDED.source_run_at, reason=EXCLUDED.reason, updated_at=now(), "
        "key_schema_version=EXCLUDED.key_schema_version, fingerprint_schema_version=EXCLUDED.fingerprint_schema_version, "
        "execution_fingerprint=EXCLUDED.execution_fingerprint, lifecycle_status=EXCLUDED.lifecycle_status, "
        "source_verifier_run_id=EXCLUDED.source_verifier_run_id, source_config_version=EXCLUDED.source_config_version, "
        "source_threshold_version=EXCLUDED.source_threshold_version, contributing_seat_ids=EXCLUDED.contributing_seat_ids, "
        "contributing_winner_ids=EXCLUDED.contributing_winner_ids, last_observed_at=now(), "
        "last_real_signal_at=COALESCE(EXCLUDED.last_real_signal_at,archetype_verdicts.last_real_signal_at), "
        "latched_at=CASE WHEN EXCLUDED.lifecycle_status='certified' AND EXCLUDED.latched_at IS NULL "
        "THEN NULL ELSE COALESCE(EXCLUDED.latched_at, archetype_verdicts.latched_at) END"
    )
    contributors_by_key = defaultdict(list)
    for row in rows:
        contributors_by_key[row["archetype_key"]].append(row)
    for key, pooled in pooled_by_key.items():
        contributors = contributors_by_key.get(key, [])
        seat_ids = [r["live_strategy_id"] for r in contributors]
        winner_ids = [str(r["winner_id"]) for r in contributors if r.get("winner_id") is not None]
        signal_times = [r.get("last_signal_time") for r in contributors if r.get("last_signal_time") is not None]
        last_real_signal = max(signal_times) if signal_times else None
        fingerprint = derive_execution_fingerprint(key)
        # A material semantic change opens a new fingerprint target. Preserve the
        # old proof and append a supersession event before changing its projection.
        superseded = db.execute(text(
            "SELECT id,execution_fingerprint,key_schema_version,fingerprint_schema_version,status,reason,"
            "source_verifier_run_id,source_run_at,source_config_version,source_threshold_version,"
            "contributing_seat_ids,contributing_winner_ids,first_observed_at,last_observed_at,last_real_signal_at "
            "FROM archetype_certificates WHERE archetype_key=:key AND superseded_at IS NULL "
            "AND execution_fingerprint <> :fingerprint"
        ), {"key": key, "fingerprint": fingerprint}).mappings().all()
        for prior in superseded:
            db.execute(text(
                "UPDATE archetype_certificates SET superseded_at=:run_at,superseded_by_fingerprint=:fingerprint "
                "WHERE id=:id AND superseded_at IS NULL"
            ), {"id": prior["id"], "run_at": run_at, "fingerprint": fingerprint})
            db.execute(text(
                "INSERT INTO archetype_certificate_events (certificate_id,archetype_key,key_schema_version,"
                "execution_fingerprint,fingerprint_schema_version,event_type,resulting_lifecycle,status,reason,"
                "source_verifier_run_id,source_run_at,source_config_version,source_threshold_version,"
                "contributing_seat_ids,contributing_winner_ids,first_observed_at,last_observed_at,last_real_signal_at,"
                "supersedes_fingerprint,idempotency_key) VALUES ("
                ":certificate_id,:key,:key_schema,:old_fingerprint,:fp_schema,'superseded','superseded',:status,:reason,"
                ":run_id,:run_at,:config_version,:threshold_version,CAST(:seat_ids AS jsonb),CAST(:winner_ids AS jsonb),"
                ":first_observed,:last_observed,:last_real_signal,:new_fingerprint,:idempotency) "
                "ON CONFLICT (idempotency_key) DO NOTHING"
            ), {"certificate_id": prior["id"], "key": key, "key_schema": prior["key_schema_version"],
                "old_fingerprint": prior["execution_fingerprint"], "fp_schema": prior["fingerprint_schema_version"],
                "status": prior["status"], "reason": prior["reason"], "run_id": "archetype_verify/v2",
                "run_at": run_at, "config_version": prior["source_config_version"],
                "threshold_version": prior["source_threshold_version"],
                "seat_ids": json.dumps(prior["contributing_seat_ids"] or []),
                "winner_ids": json.dumps(prior["contributing_winner_ids"] or []),
                "first_observed": prior["first_observed_at"], "last_observed": prior["last_observed_at"],
                "last_real_signal": prior["last_real_signal_at"], "new_fingerprint": fingerprint,
                "idempotency": f"superseded:{prior['id']}:{fingerprint}"})
        lifecycle = "certified" if pooled["status"] == "archetype_verified" else "certifying"
        pooled_status = pooled["status"]
        reason = pooled["reason"]
        prior_certificate = db.execute(text(
            "SELECT id FROM archetype_certificates WHERE archetype_key=:key "
            "AND key_schema_version=:key_schema AND execution_fingerprint=:fingerprint "
            "AND fingerprint_schema_version=:fp_schema"
        ), {"key": key, "key_schema": ARCHETYPE_KEY_SCHEMA_VERSION, "fingerprint": fingerprint,
            "fp_schema": EXECUTION_FINGERPRINT_SCHEMA_VERSION}).mappings().first()
        pre_ever_certified = bool(prior_certificate and db.execute(text(
            "SELECT 1 FROM archetype_certificate_events WHERE certificate_id=:certificate_id "
            "AND resulting_lifecycle='certified' LIMIT 1"
        ), {"certificate_id": prior_certificate["id"]}).scalar())
        divergent = divergent_contributors(contributors)
        # #1521: the latch mutates the CERTIFICATE state written below. It deliberately runs
        # AFTER _build_shadow_rows has already decided inheritance against the pre-latch pooled
        # status — see decide_certificate_latch's docstring for why the two gates stay apart.
        outcome, lifecycle, pooled_status, reason = decide_certificate_latch(
            pre_ever_certified, lifecycle, pooled["status"], pooled["reason"], divergent)
        latched = outcome == "latched"
        if outcome:
            counts[outcome] += 1
        db.execute(upsert, {
            "key": key, "status": pooled_status, "matched": pooled["pooled_matched"],
            "t0": pooled["pooled_t0"], "regimes": pooled["pooled_regimes"],
            "seats": pooled["distinct_seats"], "verified": pooled["verified_seats"],
            "every_t0": pooled["every_contributor_t0_zero"], "run_at": run_at,
            "reason": reason, "key_schema": ARCHETYPE_KEY_SCHEMA_VERSION,
            "fp_schema": EXECUTION_FINGERPRINT_SCHEMA_VERSION, "fingerprint": fingerprint,
            "lifecycle": lifecycle,
            "run_id": "archetype_verify/v2", "config_version": "cross_trade_executor/v4.1",
            "threshold_version": "archetype_pool_thresholds/v1", "seat_ids": json.dumps(seat_ids),
            "winner_ids": json.dumps(winner_ids),
            "last_real_signal": last_real_signal,
            "latched_at": run_at if latched else None,
        })
        certificate_id = db.execute(text(
            "INSERT INTO archetype_certificates (archetype_key,key_schema_version,execution_fingerprint,"
            "fingerprint_schema_version,lifecycle_status,status,reason,source_verifier_run_id,source_run_at,"
            "source_config_version,source_threshold_version,contributing_seat_ids,contributing_winner_ids,"
            "first_observed_at,last_observed_at,last_real_signal_at) VALUES ("
            ":key,:key_schema,:fingerprint,:fp_schema,:lifecycle,:status,:reason,:run_id,:run_at,"
            ":config_version,:threshold_version,CAST(:seat_ids AS jsonb),CAST(:winner_ids AS jsonb),"
            "now(),now(),:last_real_signal) ON CONFLICT "
            "(archetype_key,key_schema_version,execution_fingerprint,fingerprint_schema_version) "
            # #1173 (secondary): was DO NOTHING, which left the parent row's status columns frozen at
            # first-insert values — a certificate first inserted as certifying/archetype_unverified
            # kept reading stale even after its verdict reached archetype_verified/certified (the
            # authoritative state lived only in archetype_verdicts + the event stream). Refresh the
            # parent's lifecycle_status/status/reason + last_observed_at on every re-observation so
            # any consumer reading archetype_certificates directly gets the current verdict. Mirrors
            # the archetype_verdicts DO UPDATE pattern above.
            "DO UPDATE SET lifecycle_status=EXCLUDED.lifecycle_status,status=EXCLUDED.status,"
            "reason=EXCLUDED.reason,last_observed_at=now() RETURNING id"
        ), {"key": key, "key_schema": ARCHETYPE_KEY_SCHEMA_VERSION, "fingerprint": fingerprint,
            "fp_schema": EXECUTION_FINGERPRINT_SCHEMA_VERSION, "lifecycle": lifecycle,
            "status": pooled_status, "reason": reason, "run_id": "archetype_verify/v2",
            "run_at": run_at, "config_version": "cross_trade_executor/v4.1",
            "threshold_version": "archetype_pool_thresholds/v1", "seat_ids": json.dumps(seat_ids),
            "winner_ids": json.dumps(winner_ids),
            "last_real_signal": last_real_signal}).scalar()
        certificate = db.execute(text(
            "SELECT id,superseded_at FROM archetype_certificates WHERE archetype_key=:key "
            "AND key_schema_version=:key_schema AND execution_fingerprint=:fingerprint "
            "AND fingerprint_schema_version=:fp_schema"
        ), {"key": key, "key_schema": ARCHETYPE_KEY_SCHEMA_VERSION, "fingerprint": fingerprint,
            "fp_schema": EXECUTION_FINGERPRINT_SCHEMA_VERSION}).mappings().one()
        certificate_id = certificate["id"]
        if certificate["superseded_at"] is not None:
            db.execute(text(
                "UPDATE archetype_certificates SET superseded_at=NULL,superseded_by_fingerprint=NULL "
                "WHERE id=:certificate_id"
            ), {"certificate_id": certificate_id})
        latest_event = db.execute(text(
            "SELECT id,event_type,resulting_lifecycle,status,reason,pooled_matched,pooled_t0,pooled_regimes,"
            "distinct_seats,verified_seats,contributing_seat_ids,contributing_winner_ids,last_real_signal_at "
            "FROM archetype_certificate_events WHERE certificate_id=:certificate_id "
            "ORDER BY created_at DESC,id DESC LIMIT 1"
        ), {"certificate_id": certificate_id}).mappings().first()
        ever_certified = bool(db.execute(text(
            "SELECT 1 FROM archetype_certificate_events WHERE certificate_id=:certificate_id "
            "AND resulting_lifecycle='certified' LIMIT 1"
        ), {"certificate_id": certificate_id}).scalar())
        prior_lifecycle = latest_event["resulting_lifecycle"] if latest_event else None
        # `ever_certified` (read from the event stream, which the certificate INSERT above does
        # not touch) is by construction equal to the `pre_ever_certified` probe that already
        # decided the latch before the archetype_verdicts upsert. The latch is NOT recomputed
        # here: recomputing it would need a second upsert, and two writes per key is how the
        # persisted verdict and the certificate drift apart. Single decision point, above.
        # archetype_certificate_events.event_type has no CHECK/enum (prod constraint probe:
        # SELECT conname FROM pg_constraint WHERE conrelid='archetype_certificate_events'
        # ::regclass AND contype='c' returns 0 rows), so the 'latched' literal is safe.
        if latched:
            event_type = "latched" if prior_lifecycle == "certified" else "recertified"
        elif prior_lifecycle == "certified" and lifecycle != "certified":
            event_type = "reopened"
            counts["reopened"] += 1
        elif lifecycle == "certified" and ever_certified and prior_lifecycle != "certified":
            event_type = "recertified"
        elif prior_lifecycle == lifecycle:
            event_type = "observed"
        else:
            event_type = lifecycle
        evidence_payload = {
            "lifecycle": lifecycle,
            "status": pooled_status,
            "reason": reason,
            "latched": latched,
            "matched": pooled["pooled_matched"],
            "t0": pooled["pooled_t0"],
            "regimes": pooled["pooled_regimes"],
            "seats": pooled["distinct_seats"],
            "verified": pooled["verified_seats"],
            "seat_ids": sorted(seat_ids),
            "winner_ids": sorted(winner_ids),
            "last_real_signal": str(last_real_signal) if last_real_signal else None,
        }
        if latest_event:
            prior_payload = {
                "lifecycle": latest_event["resulting_lifecycle"],
                "status": latest_event["status"],
                "reason": latest_event["reason"],
                "latched": latest_event["event_type"] == "latched",
                "matched": latest_event["pooled_matched"],
                "t0": latest_event["pooled_t0"],
                "regimes": latest_event["pooled_regimes"],
                "seats": latest_event["distinct_seats"],
                "verified": latest_event["verified_seats"],
                "seat_ids": sorted(latest_event["contributing_seat_ids"] or []),
                "winner_ids": sorted(latest_event["contributing_winner_ids"] or []),
                "last_real_signal": str(latest_event["last_real_signal_at"])[:10]
                if latest_event["last_real_signal_at"] else None,
            }
            if event_type in {"observed", "latched"} and evidence_payload == prior_payload:
                continue
        evidence_hash = hashlib.sha256(
            json.dumps(evidence_payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        transition_from = latest_event["id"] if latest_event and event_type != "observed" else "evidence"
        db.execute(text(
            "INSERT INTO archetype_certificate_events (certificate_id,archetype_key,key_schema_version,"
            "execution_fingerprint,fingerprint_schema_version,event_type,resulting_lifecycle,status,reason,"
            "source_verifier_run_id,source_run_at,source_config_version,source_threshold_version,pooled_matched,"
            "pooled_t0,pooled_regimes,distinct_seats,verified_seats,contributing_seat_ids,contributing_winner_ids,"
            "first_observed_at,last_observed_at,last_real_signal_at,reopens_event_id,idempotency_key) VALUES ("
            ":certificate_id,:key,:key_schema,:fingerprint,:fp_schema,:event_type,:lifecycle,:status,:reason,"
            ":run_id,:run_at,:config_version,:threshold_version,:matched,:t0,:regimes,:seats,:verified,"
            "CAST(:seat_ids AS jsonb),CAST(:winner_ids AS jsonb),now(),now(),:last_real_signal,:reopens_event_id,:idempotency) "
            "ON CONFLICT (idempotency_key) DO NOTHING"
        ), {"certificate_id": certificate_id, "key": key, "key_schema": ARCHETYPE_KEY_SCHEMA_VERSION,
            "fingerprint": fingerprint, "fp_schema": EXECUTION_FINGERPRINT_SCHEMA_VERSION,
            "event_type": event_type, "lifecycle": lifecycle, "status": pooled_status,
            "reason": reason, "run_id": "archetype_verify/v2", "run_at": run_at,
            "config_version": "cross_trade_executor/v4.1", "threshold_version": "archetype_pool_thresholds/v1",
            "matched": pooled["pooled_matched"], "t0": pooled["pooled_t0"],
            "regimes": pooled["pooled_regimes"], "seats": pooled["distinct_seats"],
            "verified": pooled["verified_seats"], "seat_ids": json.dumps(seat_ids),
            "winner_ids": json.dumps(winner_ids),
            "last_real_signal": last_real_signal,
            "reopens_event_id": latest_event["id"] if event_type == "reopened" and latest_event else None,
            "idempotency": f"archetype_verify:{key}:{fingerprint}:{event_type}:{transition_from}:{evidence_hash}"})

    metadata_update = text(
        "UPDATE live_strategies SET archetype_key=:key, archetype_status=:status, updated_at=now() "
        "WHERE id=:id AND winner_id=:winner_id AND role='bench' "
        "AND (archetype_key IS DISTINCT FROM :key OR archetype_status IS DISTINCT FROM :status)"
    )
    for row in rows:
        db.execute(metadata_update, {
            "id": row["live_strategy_id"], "winner_id": row["winner_id"],
            "key": row["archetype_key"], "status": row["archetype_status"],
        })
    return counts


def apply_inherited_promotions(db, rows, run_at, *, dry_run, armed):
    from sqlalchemy import text

    counts = {"promoted": 0, "deferred": 0, "skipped": 0, "observed": 0, "write_failures": 0}
    candidates = [r for r in rows or [] if r.get("inherited_status") == "inherit_execution_verified"]
    for row in candidates:
        sid = row["live_strategy_id"]
        if not armed or dry_run:
            counts["observed"] += 1
            print(f"INHERIT OBSERVE seat {sid}: {row['archetype_key']}")
            continue
        try:
            result = db.execute(text(
                "SELECT id,promoted,reason FROM inherit_archetype_bench_strategy("
                ":id,:key,:run_at,:actor)"
            ), {
                "id": sid, "key": row["archetype_key"], "run_at": run_at,
                "actor": "archetype_verify_inheritance",
            }).fetchone()
            db.commit()
            result_reason = result[2] if result is not None else "no-op"
            if result is not None and result[1]:
                counts["promoted"] += 1
                print(f"INHERIT PROMOTE seat {sid}: {result_reason}")
            elif "deferred" in str(result_reason).lower():
                counts["deferred"] += 1
                print(f"INHERIT DEFER seat {sid}: {result_reason}")
            else:
                counts["skipped"] += 1
                print(f"INHERIT SKIP seat {sid}: {result_reason}")
        except Exception as exc:
            db.rollback()
            counts["write_failures"] += 1
            print(f"ALARM: inherited promotion failed for seat {sid}; rolled back: {exc}")
    return counts


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Produce archetype fidelity verdicts and guarded inheritance writes.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--strategy-id", type=int, default=None)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    promotion_armed = INHERITANCE_ENABLED
    scoped = args.limit is not None or args.strategy_id is not None

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(repo_root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)

    from src.database.connection import SyncSessionLocal

    print("archetype_verify: instrument/archetype execution-fidelity producer")
    print(
        "archetype_verify: inheritance "
        f"operator_authorized={INHERITANCE_OPERATOR_AUTHORIZED} "
        f"promotion_armed={promotion_armed} (env kill switch; safety demotions remain armed)"
    )
    print(f"dry_run={args.dry_run} limit={args.limit} strategy_id={args.strategy_id}")

    db = SyncSessionLocal()
    try:
        seats = _load_seats(db, args)
        loaded_seats = len(seats)
        lifetime_by_key = _load_lifetime_evidence(db, args)
        rows, pooled_by_key, skipped = _build_shadow_rows(seats, lifetime_by_key)
        latch_counts = {"latched": 0, "diverged": 0, "reopened": 0}
        run_at = datetime.utcnow()
        complete_snapshot = not scoped and loaded_seats > 0 and skipped == 0
        if not args.dry_run and not scoped and not complete_snapshot:
            print(
                "ALARM: refusing live archetype publication from an incomplete snapshot "
                f"loaded={loaded_seats} skipped={skipped}"
            )
            return 1
        if not args.dry_run and complete_snapshot:
            try:
                _insert_shadow_rows(db, rows, run_at)
                latch_counts = _persist_live_archetype_state(db, rows, pooled_by_key, run_at) or latch_counts
                db.commit()
            except Exception as exc:
                db.rollback()
                print(f"ALARM: archetype verdict publication failed; rolled back: {exc}")
                return 1
        promotion_counts = apply_inherited_promotions(
            db, rows, run_at,
            dry_run=args.dry_run or scoped or not complete_snapshot,
            armed=promotion_armed,
        )
        inherited = _load_inherited_verified_seats(db, args) if (args.dry_run or complete_snapshot) else []
        demote_counts = apply_inherited_demotions(
            db, inherited,
            dry_run=args.dry_run or scoped or not complete_snapshot,
            armed=True,
        )
    finally:
        db.close()

    total_seats = len(rows)
    total_archetypes = len(pooled_by_key)
    archetype_verified_count = sum(1 for v in pooled_by_key.values() if v.get("status") == "archetype_verified")
    would_inherit_count = sum(1 for row in rows if row.get("inherited_status") == "inherit_execution_verified")
    inherit_pending_count = sum(1 for row in rows if row.get("inherited_status") == "inherit_pending")
    gold_gated_count = sum(1 for row in rows if row.get("gold_gated"))
    print(
        "SUMMARY "
        f"loaded_seats={loaded_seats} recorded_seats={total_seats} skipped_seats={skipped} "
        f"total_archetypes={total_archetypes} "
        f"archetype_verified_count={archetype_verified_count} "
        f"would_inherit_count={would_inherit_count} "
        f"inherit_pending_count={inherit_pending_count} "
        f"gold_gated_count={gold_gated_count} "
        f"lifetime_keys={len(lifetime_by_key)} "
        f"lifetime_only_keys={len(set(lifetime_by_key) - {r['archetype_key'] for r in rows})}"
    )
    print(
        "LATCH_SUMMARY "
        f"latched={latch_counts['latched']} diverged={latch_counts['diverged']} "
        f"reopened={latch_counts['reopened']}"
    )
    print(
        "INHERITANCE_SUMMARY "
        f"promoted={promotion_counts['promoted']} deferred={promotion_counts['deferred']} "
        f"skipped={promotion_counts['skipped']} observed={promotion_counts['observed']} "
        f"write_failures={promotion_counts['write_failures']}"
    )
    print(
        "DEMOTION_SUMMARY "
        f"demoted={demote_counts['demoted']} deferred={demote_counts['deferred']} "
        f"skipped={demote_counts['skipped']} observed={demote_counts['observed']} "
        f"healthy={demote_counts['healthy']} "
        f"write_failures={demote_counts['write_failures']}"
    )
    if loaded_seats == 0:
        print("WARN: archetype_verify loaded 0 seats from role='bench' cohort (no-op run; verify cohort if unexpected)")
    # A mass-skip must NOT report a healthy SUMMARY + exit 0 (silent-failure-hunter HIGH).
    # Emit the systemic ALARM token and return non-zero so a cron wrapper's EXIT_CODE path
    # reports FAILED. Per-seat skips below the threshold stay informational WARNs above.
    if should_alarm_on_skips(loaded_seats, skipped):
        print(
            f"ALARM: archetype_verify skipped {skipped}/{loaded_seats} seats on row errors "
            f"(>= {SKIP_ALARM_FRACTION:.0%}) — shadow output is unrepresentative, not a clean run"
        )
        return 1
    if promotion_counts["write_failures"] > 0 or demote_counts["write_failures"] > 0:
        print(
            "ALARM: archetype_verify write failures "
            f"promotions={promotion_counts['write_failures']} "
            f"demotions={demote_counts['write_failures']}"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
