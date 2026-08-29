from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "six_instrument_bracket_canary.py"
spec = importlib.util.spec_from_file_location("six_instrument_bracket_canary", SCRIPT)
assert spec and spec.loader
canary = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = canary
spec.loader.exec_module(canary)
NOW = datetime(2026, 8, 29, tzinfo=timezone.utc)


def event(id, order_id, *, kind="Market", action="Buy", qty=1, price=None, stop=None, oco="oco"):
    return canary.NativeOrderEvent(id, order_id, canary.TEST_ACCOUNT, "ES 09-26", action, qty, "Accepted", kind, oco, NOW, price, stop)
def fill(id, execution_id, order_id, *, action="Buy", qty=1, at=NOW, price=5000.0):
    return canary.NativeExecution(id, execution_id, order_id, canary.TEST_ACCOUNT, "ES 09-26", action, qty, price, at)


def test_fixed_sequence_and_zero_webhook_ids_are_not_native_ids():
    assert canary.SYMBOL_SEQUENCE == ("ES", "MNQ", "GC", "MCL", "ZN", "PL")
    entry, execution = canary._post_watermark_entry([event(2,"native-entry")], [fill(2,"native-fill","native-entry",at=NOW + timedelta(seconds=2))], canary.Watermarks(1,1), "ES 09-26")
    assert (entry.order_id, execution.execution_id) == ("native-entry", "native-fill")


def test_stale_duplicate_partial_wrong_and_bad_times_fail_closed():
    watermark=canary.Watermarks(1,1)
    with pytest.raises(canary.CanaryFailure): canary._post_watermark_entry([event(1,"old")], [], watermark,"ES 09-26")
    with pytest.raises(canary.CanaryFailure): canary._post_watermark_entry([event(2,"a"),event(3,"b")], [], watermark,"ES 09-26")
    with pytest.raises(canary.CanaryFailure): canary._post_watermark_entry([event(2,"a")], [fill(2,"x","a",qty=2)], watermark,"ES 09-26")
    assert canary._validate_time_pair(NOW, NOW + timedelta(seconds=2)) == 2000
    with pytest.raises(canary.CanaryFailure): canary._validate_time_pair(NOW,NOW+timedelta(seconds=2.001))
    with pytest.raises(canary.CanaryFailure): canary._validate_time_pair(NOW,NOW-timedelta(milliseconds=1))
    with pytest.raises(canary.CanaryFailure): canary._validate_time_pair(NOW.replace(tzinfo=None),NOW)


def test_protective_oco_tick_topology_and_distinct_natural_exits():
    entry=fill(2,"entry-fill","entry")
    tp,sl,topology=canary._protective_topology([event(2,"tp",kind="Limit",action="Sell",price=5002.5),event(3,"sl",kind="Stop Market",action="Sell",stop=4997.5)],canary.Watermarks(1,1),"ES 09-26",entry,.25)
    assert topology["tp_price"] == 5002.5 and topology["sl_price"] == 4997.5
    assert canary._natural_exit([fill(3,"tp-fill",tp.order_id,action="Sell")],canary.Watermarks(1,1),tp,sl)[0] == "natural_tp"
    assert canary._natural_exit([fill(3,"sl-fill",sl.order_id,action="Sell")],canary.Watermarks(1,1),tp,sl)[0] == "natural_sl"
    with pytest.raises(canary.CanaryFailure): canary._protective_topology([event(2,"tp",kind="Limit",action="Sell",price=5002.5,oco="a"),event(3,"sl",kind="Stop",action="Sell",stop=4997.5,oco="b")],canary.Watermarks(1,1),"ES 09-26",entry,.25)


def test_stale_failed_wrong_and_ambiguous_certification_block():
    cert=canary.Certification(1,9,"ES 09-26","pass",NOW)
    assert canary._passing_certification([cert],"ES 09-26",NOW).id == 1
    for rows in ([], [canary.Certification(1,9,"ES 09-26","fail",NOW)], [canary.Certification(1,9,"ES 12-26","pass",NOW)], [cert,cert]):
        with pytest.raises(canary.CanaryFailure): canary._passing_certification(rows,"ES 09-26",NOW)
