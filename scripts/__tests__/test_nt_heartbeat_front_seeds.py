"""Static contract: RalphTickHeartbeatExporter seeds current front contracts.

2026-10-08 prod: SEED_INSTRUMENTS was a hardcoded list of mostly expired SEP26
contracts. After an NT restart only GC/MGC were hooked (tracked=16 scheduled=2),
the executor's stale-tick gate saw every other front as frozen, and the fleet
freeze gate (#2115 A) would block entries, so no order could ever hook them.
"""
from datetime import date
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
CS = (ROOT / "services/nt-webhook/RalphTickHeartbeatExporter.cs").read_text(encoding="utf-8")

# Roots the executor trades (2026-10-09).
TRADED_ROOTS = {
    "CL", "ES", "GC", "HG", "M2K", "MCL", "MES", "MGC", "MNQ", "MYM", "NG",
    "NQ", "PL", "QM", "RTY", "SI", "UB", "YM", "ZB", "ZF", "ZS",
}


def _array(name: str) -> list:
    start = CS.index(f"private static readonly string[] {name} = new string[]")
    body = CS[start:CS.index("};", start)]
    return re.findall(r'"([^"]+)"', body)


def _method(fragment: str) -> str:
    start = CS.index(fragment)
    i = CS.index("{", CS.index(")", start))
    depth = 0
    for j in range(i, len(CS)):
        depth += {"{": 1, "}": -1}.get(CS[j], 0)
        if depth == 0:
            return CS[i:j + 1]
    raise AssertionError(fragment)


def test_hardcoded_expired_seed_list_is_gone():
    assert "SEED_INSTRUMENTS" not in CS
    assert not re.search(r'"[A-Z0-9]+ (JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\d\d"', CS)


def test_all_traded_roots_are_seeded():
    roots = _array("SEED_ROOTS")
    assert len(roots) == len(set(roots))
    assert set(roots) == TRADED_ROOTS


def test_fallback_covers_every_root_once_in_nt_fullname_form():
    fallbacks = _array("FALLBACK_FRONT_CONTRACTS")
    for name in fallbacks:
        assert re.fullmatch(r"[A-Z0-9]+ \d\d-\d\d", name), name
    assert sorted(n.split(" ")[0] for n in fallbacks) == sorted(TRADED_ROOTS)


# Fixed reference date: the static fallbacks are a snapshot of the contracts
# traded when they were written. Runtime skips aged fallbacks and resolves the
# current front (test_runtime_never_hooks_an_expired_fallback), so comparing
# against date.today() would only turn this test red after a normal roll.
FALLBACK_SNAPSHOT_DATE = date(2026, 10, 9)


def test_no_seed_was_expired_when_written():
    today = FALLBACK_SNAPSHOT_DATE
    for name in _array("FALLBACK_FRONT_CONTRACTS"):
        month, year = (int(x) for x in name.split(" ")[1].split("-"))
        assert (2000 + year, month) >= (today.year, today.month), f"{name} is expired"


def test_runtime_never_hooks_an_expired_fallback():
    body = _method("private void EnsureFrontContractSeeds(")
    assert "DateTime currentMonth = new DateTime(now.Year, now.Month, 1);" in body
    guard = body.index("if (fallback.Expiry >= currentMonth)")
    assert body.index("TrySubscribeInstrument(fallback);", guard) > guard
    assert body.count("TrySubscribeInstrument(fallback);") == 1
    assert "frontExpiry >= currentMonth" in body


def test_front_is_resolved_through_the_rollover_table():
    body = _method("private void EnsureFrontContractSeeds(")
    assert "fallback.MasterInstrument.GetNextExpiry(now)" in body
    assert 'frontExpiry.ToString("MM-yy", CultureInfo.InvariantCulture)' in body
    assert "Instrument front = Instrument.GetInstrument(frontName);" in body
    assert "TrySubscribeInstrument(front);" in body
    # Per-root failures log and continue; they never abort the loop.
    assert body.count("LogSeedFailureOnce(") >= 5
    assert "continue;" in body and "return" not in body
    assert body.count("catch (Exception ex)") == 2


def test_front_resolution_runs_at_startup_and_on_every_heartbeat_tick():
    active = CS.split("else if (State == State.Active)", 1)[1].split("else if (State == State.Terminated)", 1)[0]
    assert "EnsureFrontContractSeeds();" in active
    tick = _method("private void SafeFireHeartbeats(")
    dispatch = tick.split("MainThreadDispatcher.InvokeAsync(", 1)[1]
    assert dispatch.index("EnsureFrontContractSeeds();") < dispatch.index("EvaluateFeedSelfHeal();")
    seed_try = dispatch.split("EnsureFrontContractSeeds();", 1)[0]
    # Not gated on the self-heal kill switch.
    assert "_feedSelfHealEnabled" not in seed_try
    assert "MD_FRONT_SEED_TICK_FAILED" in dispatch


def test_subscription_dedups_so_per_tick_resolution_is_cheap():
    body = _method("private void TrySubscribeInstrument(Instrument inst)")
    assert "if (!_mdSubscribed.Add(full))" in body
