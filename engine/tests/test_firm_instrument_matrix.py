"""Tests for the per-firm tradable instrument matrix (issue #698).

The module under test imports only stdlib at import time, so these tests are
immune to the sibling pytest sys.modules pollution (pandas/numpy MagicMock)
that bites engine tests importing heavy deps. No fixtures needed.
"""

from pathlib import Path

import pytest

from src.core import firm_instrument_matrix as M


# ---------------------------------------------------------------------------
# Schema integrity
# ---------------------------------------------------------------------------
def test_overrides_reference_known_firms_and_symbols():
    for firm, cells in M.FIRM_OVERRIDES.items():
        assert firm in M.FIRMS, f"override firm '{firm}' not in canonical FIRMS roster"
        for symbol, (state, prov) in cells.items():
            assert symbol in M.GLOBAL_ACTIVE, f"override symbol '{symbol}' not in instruments snapshot"
            assert state in M.ALL_STATES, f"override ({firm},{symbol}) has bad state '{state}'"
            assert prov and prov.strip(), f"override ({firm},{symbol}) has empty provenance"


def test_no_override_allows_a_globally_inactive_symbol():
    # You cannot ALLOW/CAVEAT a symbol the engine produces no winners for.
    for firm, cells in M.FIRM_OVERRIDES.items():
        for symbol, (state, _prov) in cells.items():
            if not M.GLOBAL_ACTIVE[symbol]:
                assert state == M.DISALLOWED, (
                    f"({firm},{symbol}) is globally inactive but override state is {state}"
                )


def test_instruments_snapshot_is_complete_40_symbols():
    assert len(M.INSTRUMENTS) == 40
    assert set(M.INSTRUMENTS) == set(M.GLOBAL_ACTIVE) == set(M.INSTRUMENT_FAMILY)


# ---------------------------------------------------------------------------
# The four acceptance-criterion states are all reachable
# ---------------------------------------------------------------------------
def test_all_four_states_are_representable():
    rendered_states = {
        M.availability(f, s).state for f in M.FIRMS for s in M.INSTRUMENTS
    }
    # allowed (apex ES), disallowed (any inactive), unknown (mffu/unseeded) must appear.
    assert M.ALLOWED in rendered_states
    assert M.DISALLOWED in rendered_states
    assert M.UNKNOWN in rendered_states


# ---------------------------------------------------------------------------
# Resolution order (#440: global backbone first, then per-firm override)
# ---------------------------------------------------------------------------
def test_globally_inactive_is_disallowed_for_every_firm():
    # SIL is active=f in the snapshot -> DISALLOWED everywhere, even with no override.
    assert not M.GLOBAL_ACTIVE["SIL"]
    for firm in M.FIRMS:
        assert M.availability(firm, "SIL").state == M.DISALLOWED


def test_apex_metals_allowed_corrects_stale_ban():
    # The headline correction: metals are tradable on Apex now.
    for sym in ("GC", "SI", "MGC", "HG", "PL"):
        av = M.availability("apex", sym)
        assert av.state == M.ALLOWED, f"apex {sym} should be ALLOWED, got {av.state}"
        assert av.provenance


def test_globally_active_but_unseeded_is_unknown():
    # mffu has no live seats -> a globally-active instrument resolves to UNKNOWN.
    assert M.GLOBAL_ACTIVE["ES"]
    assert M.availability("mffu", "ES").state == M.UNKNOWN


def test_unknown_symbol_resolves_unknown_with_snapshot_note():
    av = M.availability("apex", "ZZZ")
    assert av.state == M.UNKNOWN
    assert "snapshot" in av.provenance.lower()


def test_availability_strips_contract_suffix():
    assert M.base_symbol("ES.v.0") == "ES"
    assert M.base_symbol("MGC.v.1") == "MGC"
    assert M.base_symbol("ES") == "ES"
    assert M.availability("apex", "CL.v.0").state == M.ALLOWED  # apex CL is live-fill


def test_base_symbol_uppercases_lower_and_mixed_case():
    # A lower/mixed-case instrument_id must still hit the uppercase snapshot keys,
    # else a globally-inactive symbol would fail-open to UNKNOWN.
    assert M.base_symbol("sil.v.0") == "SIL"
    assert M.base_symbol("Cl.v.0") == "CL"
    assert M.availability("apex", "sil.v.0").state == M.DISALLOWED  # not UNKNOWN
    assert M.availability("apex", "cl.v.0").state == M.ALLOWED  # apex CL allowed


def test_unknown_firm_raises_loud():
    # Fail-LOUD, not silent — a #695 hard-exclude consumer must not get a quiet
    # UNKNOWN (=> excludes nothing) for an unrecognized firm.
    assert M.is_known_firm("apex") is True
    assert M.is_known_firm("APEX") is True
    assert M.is_known_firm("notafirm") is False
    with pytest.raises(ValueError):
        M.availability("notafirm", "ES")
    with pytest.raises(ValueError):
        M.is_tradable("typo_firm", "ES")
    with pytest.raises(ValueError):
        M.is_payout_safe_excluded("typo_firm", "SIL")


def test_caveat_state_contract():
    # CAVEAT is plumbed but unseeded; pin its consumer contract directly so the
    # 4th state isn't verified-by-inspection only.
    assert M._STATE_GLYPH[M.CAVEAT] == "⚠️"
    assert M.CAVEAT in M.ALL_STATES


# ---------------------------------------------------------------------------
# Consumer helpers
# ---------------------------------------------------------------------------
def test_is_tradable_only_true_for_allowed():
    assert M.is_tradable("apex", "CL") is True           # allowed (live-fill)
    assert M.is_tradable("apex", "SIL") is False          # disallowed
    assert M.is_tradable("mffu", "ES") is False           # unknown -> not auto-tradable


def test_hard_exclude_fires_only_on_disallowed():
    assert M.is_payout_safe_excluded("apex", "SIL") is True    # disallowed -> exclude
    assert M.is_payout_safe_excluded("mffu", "ES") is False    # unknown -> do NOT exclude
    assert M.is_payout_safe_excluded("apex", "ES") is False    # allowed -> do NOT exclude


# ---------------------------------------------------------------------------
# Seat audit (report-only; no auto-disable)
# ---------------------------------------------------------------------------
def test_audit_seats_buckets():
    rows = [
        M.SeatRow("apex", "CL.v.0", "live", 1),       # allowed -> omitted
        M.SeatRow("apex", "SIL.v.0", "bench", 1),     # disallowed
        M.SeatRow("mffu", "ES.v.0", "bench", 2),      # unknown
        M.SeatRow(None, "GC.v.0", "live", 1),         # unattributed
    ]
    report = M.audit_seats(rows)
    assert [r["symbol"] for r in report["disallowed"]] == ["SIL"]
    assert [r["symbol"] for r in report["unknown"]] == ["ES"]
    assert [r["instrument"] for r in report["unattributed"]] == ["GC.v.0"]
    # allowed apex CL.v.0 appears in no bucket
    flat = report["disallowed"] + report["unknown"] + report["unattributed"]
    assert not any(r["firm"] == "apex" and r["symbol"] == "CL" for r in flat)


def test_audit_routes_unknown_firm_without_crashing():
    # A DB firm not yet in the roster must surface in unknown_firm, not raise.
    rows = [M.SeatRow("brandnewfirm", "ES.v.0", "live", 1)]
    report = M.audit_seats(rows)
    assert [r["firm"] for r in report["unknown_firm"]] == ["brandnewfirm"]
    assert report["disallowed"] == [] and report["unknown"] == []


def test_audit_disallowed_rows_carry_provenance():
    rows = [M.SeatRow("apex", "SIL.v.0", "bench", 1)]
    rec = M.audit_seats(rows)["disallowed"][0]
    assert "active=f" in rec["provenance"]


# ---------------------------------------------------------------------------
# Doc-snapshot drift guard — the doc table must equal render_markdown()
# (mirrors the schema-snapshot drift discipline, issue #263).
# ---------------------------------------------------------------------------
def _doc_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "prop-farming"
        / "16-INSTRUMENT-AVAILABILITY-MATRIX.md"
    )


def test_doc_matrix_snapshot_matches_render():
    doc = _doc_path()
    if not doc.exists():
        pytest.skip("matrix doc not present in this checkout")
    text = doc.read_text()
    begin, end = M.MATRIX_BEGIN, M.MATRIX_END
    assert text.count(begin) == 1, "doc must contain exactly one BEGIN marker"
    assert text.count(end) == 1, "doc must contain exactly one END marker"
    b, e = text.index(begin), text.index(end)
    assert b < e, "BEGIN marker must precede END marker"
    embedded = text[b : e + len(end)].strip()
    assert embedded == M.render_markdown().strip(), (
        "doc matrix is STALE — regenerate with "
        "`python -m src.core.firm_instrument_matrix --render` and paste between the markers"
    )
