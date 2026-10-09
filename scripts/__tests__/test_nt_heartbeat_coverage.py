"""Fixture tests for the NT heartbeat coverage-parity guard (issue #2156 item 9).

No live database: the loader and sender are injected. Contract resolution and
session hours run through the real production helpers, so these tests also
pin the executor's current contracts.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "nt_heartbeat_coverage", SCRIPTS_DIR / "nt_heartbeat_coverage.py"
)
cov = importlib.util.module_from_spec(_spec)
sys.modules["nt_heartbeat_coverage"] = cov
_spec.loader.exec_module(cov)

UTC = timezone.utc

# The 21 enabled roots as of 2026-10-09. ZS is stored bare in winners, which the
# executor canonicalizes to ZS.v.0; keep it bare here to exercise that path.
ENABLED = [
    ("CL.v.0", 1.0), ("ES.v.0", 1.0), ("GC.v.0", 1.0), ("HG.v.0", 1.0),
    ("M2K.v.0", 1.0), ("MCL.v.0", 1.0), ("MES.v.0", 1.0), ("MGC.v.0", 1.0),
    ("MNQ.v.0", 1.0), ("MYM.v.0", 1.0), ("NG.v.0", 1.0), ("NQ.v.0", 1.0),
    ("PL.v.0", 1.0), ("QM.v.0", 1.0), ("RTY.v.0", 1.0), ("SI.v.0", 1.0),
    ("UB.v.0", 1.0), ("YM.v.0", 1.0), ("ZB.v.0", 1.0), ("ZF.v.0", 1.0),
    ("ZS", 1.0),
]

EXECUTOR_CONTRACTS_2026_10_09 = {
    "CL": "CL 11-26", "ES": "ES 12-26", "GC": "GC 12-26", "HG": "HG 12-26",
    "M2K": "M2K 12-26", "MCL": "MCL 11-26", "MES": "MES 12-26", "MGC": "MGC 12-26",
    "MNQ": "MNQ 12-26", "MYM": "MYM 12-26", "NG": "NG 11-26", "NQ": "NQ 12-26",
    "PL": "PL 01-27", "QM": "QM 11-26", "RTY": "RTY 12-26", "SI": "SI 12-26",
    "UB": "UB 12-26", "YM": "YM 12-26", "ZB": "ZB 12-26", "ZF": "ZF 12-26",
    "ZS": "ZS 11-26",
}

# Expired-month rows that were really in prod; the guard must look past them.
LEGACY_ROWS = [
    ("ES SEP26", "2026-09-18T21:00:00"), ("ES 09-26", "2026-08-19T20:59:58"),
    ("CL OCT26", "2026-09-21T01:39:51"), ("PL OCT26", "2026-10-05T14:33:42"),
    ("GC 12-26", "2026-08-19T20:59:58"), ("DORA_TEST 99-99", "2026-07-07T12:13:38"),
]


def _ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw).replace(tzinfo=UTC)


def _hb(instrument: str, last_tick: str) -> "cov.Heartbeat":
    ts = _ts(last_tick)
    return cov.Heartbeat(instrument, ts, ts + timedelta(seconds=2), "nt_marketdata", "IBKR")


def state_0230() -> list:
    """Prod at 2026-10-09 02:30 UTC: only GC/MGC were ticking."""
    rows = [
        ("GC DEC26", "2026-10-09T02:29:50"), ("MGC DEC26", "2026-10-09T02:29:52"),
        ("ES DEC26", "2026-10-09T02:24:00"), ("HG DEC26", "2026-10-09T02:24:00"),
        ("CL NOV26", "2026-10-09T02:24:00"), ("SI DEC26", "2026-10-09T02:24:00"),
        ("NQ DEC26", "2026-10-09T02:23:00"),
        ("PL JAN27", "2026-10-09T02:19:00"),
        ("ZS NOV26", "2026-10-08T18:19:00"),
    ]
    for inst in ("MES", "MNQ", "MYM", "M2K", "YM", "RTY", "ZB", "ZF", "UB"):
        rows.append((f"{inst} DEC26", "2026-10-08T20:59:00"))
    for inst in ("MCL", "NG", "QM"):
        rows.append((f"{inst} NOV26", "2026-10-08T20:59:00"))
    return [_hb(i, t) for i, t in rows + LEGACY_ROWS]


def state_0322() -> list:
    """Prod at 2026-10-09 03:22 UTC after the NT restart: all 21 fresh."""
    rows = []
    for idx, (root, contract) in enumerate(sorted(EXECUTOR_CONTRACTS_2026_10_09.items())):
        month = {"11": "NOV", "12": "DEC", "01": "JAN"}[contract.split()[1][:2]]
        year = contract.split()[1][-2:]
        rows.append((f"{root} {month}{year}", f"2026-10-09T03:{20 + idx % 2:02d}:{(idx * 3) % 60:02d}"))
    return [_hb(i, t) for i, t in rows + LEGACY_ROWS]


class Sender:
    def __init__(self, ok: bool = True):
        self.calls: list[tuple[str, list]] = []
        self.ok = ok

    def __call__(self, message, findings):
        self.calls.append((message, list(findings)))
        return self.ok


def _results(text: str) -> dict:
    payload = json.loads(text.strip().splitlines()[-1])
    return {r["root"]: r for r in payload["results"]}


def _run_cap(tmp_path, now, heartbeats, **kw):
    sender = kw.pop("sender", Sender())
    out = io.StringIO()
    enabled = kw.pop("enabled", ENABLED)
    rc = cov.run(
        now_utc=_ts(now),
        stale_minutes=kw.pop("stale_minutes", cov.DEFAULT_STALE_MINUTES),
        state_file=kw.pop("state_file", tmp_path / "state.json"),
        dry_run=kw.pop("dry_run", False),
        as_json=True,
        loader=kw.pop("loader", lambda: (list(enabled), list(heartbeats))),
        sender=sender,
        out=out,
        **kw,
    )
    return rc, out.getvalue(), sender


# --------------------------------------------------------------------------- #
# Production resolver parity
# --------------------------------------------------------------------------- #

def test_resolver_matches_executor_contracts_on_2026_10_09():
    targets = cov.resolve_targets(ENABLED, _ts("2026-10-09T02:30:00"))
    assert {root: contract for root, (_, contract) in targets.items()} == EXECUTOR_CONTRACTS_2026_10_09


def test_nt_name_mapping_joins_month_names_and_numeric():
    assert cov.canonical_nt_contract("ES DEC26") == cov.canonical_nt_contract("ES 12-26") == "ES 12-26"
    assert cov.canonical_nt_contract("PL JAN27") == "PL 01-27"


def test_fractional_full_size_trades_the_micro_like_the_executor():
    assert cov.effective_instrument("ES.v.0", 0.3) == "MES.v.0"
    assert cov.effective_instrument("ES.v.0", 1.0) == "ES.v.0"
    assert cov.effective_instrument("ES.v.0", 0.01) is None  # executor skips qty 0
    assert cov.effective_instrument("ZS", 1.0) == "ZS.v.0"
    assert cov.effective_instrument("NG.v.0", 0.5) == "NG.v.0"  # no NG micro mapping


# --------------------------------------------------------------------------- #
# Acceptance replays
# --------------------------------------------------------------------------- #

def test_replay_2026_10_09_0230_pages_19_roots(tmp_path):
    rc, text, sender = _run_cap(tmp_path, "2026-10-09T02:30:00", state_0230())
    results = _results(text)

    assert rc == 1
    flagged = {root for root, r in results.items() if r["status"] in cov.FINDING_STATUSES}
    assert len(flagged) == 19
    assert flagged == set(EXECUTOR_CONTRACTS_2026_10_09) - {"GC", "MGC"}
    assert results["GC"]["status"] == results["MGC"]["status"] == cov.STATUS_OK
    assert all(results[root]["status"] == cov.STATUS_FROZEN for root in flagged)
    # Freshly frozen liquid roots are caught, not just the ones dead since 20:59.
    assert results["ES"]["age_minutes"] == 6.0
    assert results["NQ"]["age_minutes"] == 7.0

    assert len(sender.calls) == 1
    message, findings = sender.calls[0]
    assert len(findings) == 19
    for root in flagged:
        assert f"<b>{root}</b>" in message
    assert "frozen" in message
    assert "docs/NT_ADDON_DEPLOY.md" in message
    assert "reconnect" in message and "restart NinjaTrader" in message
    assert sum(1 for line in text.splitlines() if line.startswith("COVERAGE: ")) == 21
    assert "SUMMARY: status=findings roots=21 ok=2" in text


def test_replay_2026_10_09_0322_is_silent(tmp_path):
    rc, text, sender = _run_cap(tmp_path, "2026-10-09T03:22:00", state_0322())
    results = _results(text)
    assert rc == 0
    assert sender.calls == []
    assert {r["status"] for r in results.values()} == {cov.STATUS_OK}
    assert len(results) == 21
    assert not (tmp_path / "state.json").exists()


def test_missing_root(tmp_path):
    heartbeats = [hb for hb in state_0322() if cov.normalize_root(hb.instrument) != "ES"]
    rc, text, sender = _run_cap(tmp_path, "2026-10-09T03:22:00", heartbeats)
    results = _results(text)
    assert rc == 1
    assert results["ES"]["status"] == cov.STATUS_MISSING_ROOT
    # MES is a different instrument and must not mask or inherit ES's gap.
    assert results["MES"]["status"] == cov.STATUS_OK
    assert [f.root for f in sender.calls[0][1]] == ["ES"]
    assert "missing_root" in sender.calls[0][0]


def test_roll_mismatch_cl_nov26_while_executor_resolves_cl_12_26(tmp_path):
    # From 2026-10-19 the executor's 7-day early roll moves CL to DEC.
    now = "2026-10-20T15:00:00"
    heartbeats = [_hb("CL NOV26", "2026-10-20T14:59:40"), _hb("ES DEC26", "2026-10-20T14:59:50")]
    enabled = [("CL.v.0", 1.0), ("ES.v.0", 1.0)]
    rc, text, sender = _run_cap(tmp_path, now, heartbeats, enabled=enabled)
    results = _results(text)
    assert results["CL"]["resolved_contract"] == "CL 12-26"
    assert results["CL"]["status"] == cov.STATUS_ROLL_MISMATCH
    assert "CL NOV26" in results["CL"]["detail"]
    assert results["ES"]["status"] == cov.STATUS_OK
    assert rc == 1
    assert "roll_mismatch" in sender.calls[0][0]


def test_roll_mismatch_ignores_a_fresh_back_month(tmp_path):
    # A ticking ES MAR27 must not vouch for the executor's ES 12-26.
    heartbeats = [_hb("ES MAR27", "2026-10-09T03:21:59"), _hb("ES SEP26", "2026-09-18T21:00:00")]
    rc, text, _ = _run_cap(
        tmp_path, "2026-10-09T03:22:00", heartbeats, enabled=[("ES.v.0", 1.0)]
    )
    assert _results(text)["ES"]["status"] == cov.STATUS_ROLL_MISMATCH
    assert rc == 1


# --------------------------------------------------------------------------- #
# Session awareness
# --------------------------------------------------------------------------- #

def test_grain_root_skipped_while_its_market_is_closed(tmp_path):
    # Thu 2026-10-08 19:00 UTC = 15:00 ET: CBOT grains closed 14:20-20:00 ET,
    # CME index futures open. ZS's last tick at its 14:19 ET close is not a fault.
    heartbeats = [_hb("ZS NOV26", "2026-10-08T18:19:00"), _hb("ES DEC26", "2026-10-08T18:59:58")]
    rc, text, sender = _run_cap(
        tmp_path, "2026-10-08T19:00:00", heartbeats,
        enabled=[("ZS", 1.0), ("ES.v.0", 1.0)],
    )
    results = _results(text)
    assert results["ZS"]["status"] == cov.STATUS_SKIPPED_CLOSED
    assert results["ES"]["status"] == cov.STATUS_OK
    assert rc == 0 and sender.calls == []


@pytest.mark.parametrize("now", [
    "2026-10-08T21:30:00",  # daily CME break (17:30 ET)
    "2026-10-08T22:03:00",  # just after the 18:00 ET reopen, inside the buffer
    "2026-10-10T15:00:00",  # Saturday
    "2026-10-11T20:00:00",  # Sunday before the 18:00 ET weekly open
])
def test_all_roots_skipped_when_market_closed(tmp_path, now):
    rc, text, sender = _run_cap(tmp_path, now, state_0230())
    assert {r["status"] for r in _results(text).values()} == {cov.STATUS_SKIPPED_CLOSED}
    assert rc == 0 and sender.calls == []


def test_reopen_grace_then_evaluates(tmp_path):
    # 18:07 ET: open now, but 18:02 ET (window start) was inside the buffer.
    rc, text, _ = _run_cap(tmp_path, "2026-10-08T22:07:00", state_0230())
    assert {r["status"] for r in _results(text).values()} == {cov.STATUS_SKIPPED_CLOSED}
    # 18:15 ET: the whole window is open, so stale rows are frozen again.
    rc, text, _ = _run_cap(tmp_path, "2026-10-08T22:15:00", state_0230())
    assert _results(text)["MES"]["status"] == cov.STATUS_FROZEN
    assert rc == 1


# --------------------------------------------------------------------------- #
# Dedup, failures, CLI
# --------------------------------------------------------------------------- #

def test_dedup_one_page_per_root_and_class_per_day(tmp_path):
    state_file = tmp_path / "state.json"
    first = Sender()
    rc1, _, _ = _run_cap(tmp_path, "2026-10-09T02:30:00", state_0230(),
                         sender=first, state_file=state_file)
    assert rc1 == 1 and len(first.calls) == 1

    second = Sender()
    rc2, text2, _ = _run_cap(tmp_path, "2026-10-09T02:33:00", state_0230(),
                             sender=second, state_file=state_file)
    assert rc2 == 1  # still findings: exit code is not deduped
    assert second.calls == []
    assert "paged=false new=0" in text2

    # A new class for a root on the same day pages again.
    hbs = [hb for hb in state_0230() if cov.normalize_root(hb.instrument) != "ES"]
    third = Sender()
    _run_cap(tmp_path, "2026-10-09T02:34:00", hbs, sender=third, state_file=state_file)
    assert len(third.calls) == 1
    assert "<b>ES</b> ES 12-26: missing_root (new)" in third.calls[0][0]

    # Next UTC day pages afresh.
    fourth = Sender()
    _run_cap(tmp_path, "2026-10-12T10:30:00", state_0230(), sender=fourth, state_file=state_file)
    assert len(fourth.calls) == 1


def test_undelivered_page_is_not_recorded(tmp_path):
    state_file = tmp_path / "state.json"
    rc, text, _ = _run_cap(tmp_path, "2026-10-09T02:30:00", state_0230(),
                           sender=Sender(ok=False), state_file=state_file)
    assert rc == 1
    assert "notify did not deliver" in text
    assert not state_file.exists()
    retry = Sender()
    _run_cap(tmp_path, "2026-10-09T02:33:00", state_0230(), sender=retry, state_file=state_file)
    assert len(retry.calls) == 1


def test_dry_run_never_pages_or_writes_state(tmp_path):
    state_file = tmp_path / "state.json"
    sender = Sender()
    rc, text, _ = _run_cap(tmp_path, "2026-10-09T02:30:00", state_0230(),
                           sender=sender, state_file=state_file, dry_run=True)
    assert rc == 1
    assert sender.calls == []
    assert not state_file.exists()
    assert "DRY-RUN: would page (WARNING)" in text


def test_db_failure_exits_2_and_never_passes(tmp_path):
    def broken():
        raise OSError("could not connect to server")

    sender = Sender()
    rc, text, _ = _run_cap(tmp_path, "2026-10-09T03:22:00", [], loader=broken, sender=sender)
    assert rc == 2
    assert "ERROR: coverage could not be evaluated" in text
    assert "status=error" in text
    assert sender.calls == []


def test_no_enabled_roots_is_an_operational_failure(tmp_path):
    rc, text, _ = _run_cap(tmp_path, "2026-10-09T03:22:00", state_0322(), enabled=[])
    assert rc == 2


def test_unparseable_resolved_contract_is_an_operational_failure():
    with pytest.raises(cov.OperationalError):
        cov.resolve_targets([("ES.v.0", 1.0)], _ts("2026-10-09T03:22:00"),
                            resolver=lambda *_a, **_k: "garbage")


def test_main_cli_db_failure_exit_2(monkeypatch, tmp_path, capsys):
    def broken():
        raise RuntimeError("db down")

    monkeypatch.setattr(cov, "load_db_state", broken)
    rc = cov.main(["--now", "2026-10-09T03:22:00Z", "--state-file", str(tmp_path / "s.json")])
    assert rc == 2
    assert "ERROR: coverage could not be evaluated: RuntimeError: db down" in capsys.readouterr().out


def test_unparseable_resolved_contract_exits_2(tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "_instrument_for_nt", lambda *_a, **_k: "garbage")
    rc, text, sender = _run_cap(tmp_path, "2026-10-09T03:22:00", state_0322())
    assert rc == 2 and sender.calls == []


# --------------------------------------------------------------------------- #
# Sol round 1: operational failures never exit 1; future ticks never vouch
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-3"])
def test_non_finite_or_non_positive_stale_minutes_exit_2(tmp_path, capsys, value):
    rc = cov.safe_main([f"--stale-minutes={value}", "--state-file", str(tmp_path / "s.json")])
    assert rc == 2
    assert "SUMMARY: status=error" in capsys.readouterr().out


def test_exception_mid_classification_exits_2(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise ValueError("cannot convert float NaN to integer")

    monkeypatch.setattr(cov, "market_open_through_window", boom)
    sender = Sender()
    rc, text, _ = _run_cap(tmp_path, "2026-10-09T02:30:00", state_0230(), sender=sender)
    assert rc == 2
    assert "ERROR: classification failed: ValueError" in text
    assert "status=findings" not in text
    assert sender.calls == []


def test_unhandled_exception_anywhere_in_main_exits_2_not_1(tmp_path, monkeypatch, capsys):
    def boom(**_kw):
        raise KeyError("unexpected")

    monkeypatch.setattr(cov, "run", boom)
    rc = cov.safe_main(["--state-file", str(tmp_path / "s.json")])
    assert rc == 2
    out = capsys.readouterr().out
    assert "ERROR: unhandled KeyError" in out and "status=findings" not in out


def test_future_dated_row_never_wins_and_pages_clock_skew(tmp_path):
    now = "2026-10-09T03:22:00"
    # A far-future row must not mask a frozen real row for the same contract.
    masked = [_hb("ES DEC26", "2026-10-09T02:24:00"), _hb("ES 12-26", "2026-10-09T05:00:00")]
    rc, text, sender = _run_cap(tmp_path, now, masked, enabled=[("ES.v.0", 1.0)])
    es = _results(text)["ES"]
    assert es["status"] == cov.STATUS_FROZEN
    assert es["heartbeat_instrument"] == "ES DEC26"
    assert rc == 1

    # Only a future row: liveness is unknown, so it pages as clock_skew.
    rc, text, sender = _run_cap(
        tmp_path, now, [_hb("ES DEC26", "2026-10-09T03:30:00")],
        enabled=[("ES.v.0", 1.0)], state_file=tmp_path / "s2.json",
    )
    es = _results(text)["ES"]
    assert es["status"] == cov.STATUS_CLOCK_SKEW
    assert rc == 1
    assert "clock_skew" in sender.calls[0][0]

    # Within the 2-minute tolerance a slightly-future tick is fresh.
    rc, text, _ = _run_cap(
        tmp_path, now, [_hb("ES DEC26", "2026-10-09T03:23:30")],
        enabled=[("ES.v.0", 1.0)], state_file=tmp_path / "s3.json",
    )
    assert _results(text)["ES"]["status"] == cov.STATUS_OK
    assert rc == 0


# --------------------------------------------------------------------------- #
# Sol round 2: contract_size mirrors the executor's `or 1.0`; nothing dropped
# --------------------------------------------------------------------------- #

def test_size_zero_and_none_trade_full_size_like_executor():
    # executor.py: contract_size=float(row.contract_size or 1.0)
    assert cov.effective_instrument("ES.v.0", 0) == "ES.v.0"
    assert cov.effective_instrument("ES.v.0", 0.0) == "ES.v.0"
    assert cov.effective_instrument("ES.v.0", None) == "ES.v.0"


def test_sol_repro_size_zero_root_is_reported_not_omitted(tmp_path):
    enabled = [("ES.v.0", 0), ("NQ.v.0", 1)]
    heartbeats = [_hb("NQ DEC26", "2026-10-09T03:21:50")]
    rc, text, sender = _run_cap(tmp_path, "2026-10-09T03:22:00", heartbeats, enabled=enabled)
    results = _results(text)
    assert set(results) == {"ES", "NQ"}
    assert results["ES"]["resolved_contract"] == "ES 12-26"
    assert results["ES"]["status"] == cov.STATUS_MISSING_ROOT
    assert results["NQ"]["status"] == cov.STATUS_OK
    assert "SUMMARY: status=findings roots=2" in text
    assert rc == 1
    assert "<b>ES</b>" in sender.calls[0][0]


def test_zero_micro_fraction_is_reported_as_unmapped(tmp_path):
    rc, text, sender = _run_cap(
        tmp_path, "2026-10-09T03:22:00", state_0322(),
        enabled=[("ES.v.0", 0.01), ("NQ.v.0", 1.0)],
    )
    results = _results(text)
    assert results["ES"]["status"] == cov.STATUS_UNMAPPED
    assert "contract_size=0.01" in results["ES"]["detail"]
    assert rc == 1
    assert "unmapped" in sender.calls[0][0]
    assert "unmapped=1" in text


def test_unmapped_row_is_dropped_only_when_another_row_covers_the_root(tmp_path):
    rc, text, sender = _run_cap(
        tmp_path, "2026-10-09T03:22:00", state_0322(),
        enabled=[("ES.v.0", 0.01), ("ES.v.0", 1.0)],
    )
    assert _results(text)["ES"]["status"] == cov.STATUS_OK
    assert rc == 0 and sender.calls == []


def test_blank_instrument_is_reported_as_unmapped(tmp_path):
    rc, text, _ = _run_cap(
        tmp_path, "2026-10-09T03:22:00", state_0322(), enabled=[("", 1.0), ("NQ.v.0", 1.0)],
    )
    assert _results(text)["<blank>"]["status"] == cov.STATUS_UNMAPPED
    assert rc == 1


def test_every_enabled_row_root_appears_in_output(tmp_path):
    """Invariant: one COVERAGE line per distinct enabled root, mapped or not."""
    enabled = ENABLED + [("ES.v.0", 0), ("ZT.v.0", 0.01), ("", None)]
    rc, text, _ = _run_cap(tmp_path, "2026-10-09T03:22:00", state_0322(), enabled=enabled)
    roots = set(_results(text))
    assert roots == set(EXECUTOR_CONTRACTS_2026_10_09) | {"ZT", "<blank>"}
    lines = [line for line in text.splitlines() if line.startswith("COVERAGE: ")]
    assert len(lines) == len(roots)
