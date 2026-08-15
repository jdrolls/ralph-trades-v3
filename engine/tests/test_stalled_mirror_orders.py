"""Regression pins for the unacknowledged-mirror-order detector (#1371).

Every fixture line below is copied verbatim from the production NinjaTrader log on
``nt-windows`` (``log.20260805.00000.txt``) — a session this issue's audit flagged
at 0.25 coverage. The healthy block is 13:30, the stalled block is 16:47.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date
from pathlib import Path

_MODULE = Path(__file__).resolve().parents[2] / "scripts" / "stalled_mirror_orders.py"
_SPEC = importlib.util.spec_from_file_location("stalled_mirror_orders", _MODULE)
assert _SPEC is not None and _SPEC.loader is not None
detector = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = detector
_SPEC.loader.exec_module(detector)


FOLLOWER = "BX-M103090050562"
MASTER = "SimCT-Bulenox-2"

# --- prod, 2026-08-05 13:30 — the broker answered; NT swaps GUID -> Rithmic id ---
HEALTHY_LINES = [
    "2026-08-05 13:30:06:913|1|32|Order='1a2415e842f94cb2afe074edc7a51327/BX-M103090050562' Name=' Copied' New state='Submitted' Instrument='MNQ SEP26' Action='Buy' Limit price=0 Stop price=0 Quantity=1 Type='Market' Time in force=DAY Oco='24b042ad54134237b104fbe70f8e12ee' Filled=0 Fill price=0 Error='No error' Native error=''",
    "2026-08-05 13:30:07:002|1|32|Order='2601080566/BX-M103090050562' Name=' Copied' New state='Accepted' Instrument='MNQ SEP26' Action='Buy' Limit price=0 Stop price=0 Quantity=1 Type='Market' Time in force=DAY Oco='24b042ad54134237b104fbe70f8e12ee' Filled=0 Fill price=0 Error='No error' Native error=''",
    "2026-08-05 13:30:07:252|1|32|Order='2601080566/BX-M103090050562' Name=' Copied' New state='Filled' Instrument='MNQ SEP26' Action='Buy' Limit price=0 Stop price=0 Quantity=1 Type='Market' Time in force=DAY Oco='24b042ad54134237b104fbe70f8e12ee' Filled=1 Fill price=29973.25 Error='No error' Native error=''",
]

# --- prod, 2026-08-05 16:47 — NT submitted, the broker never answered at all ---
STALLED_LINES = [
    "2026-08-05 16:47:28:816|1|32|Order='5b09692c82784db68b4a1811222e37e6/BX-M103090050562' Name=' Copied' New state='Submitted' Instrument='MNQ SEP26' Action='Sell' Limit price=0 Stop price=0 Quantity=1 Type='Market' Time in force=DAY Oco='6f9f395f51c6467692e49d709b2c8972' Filled=0 Fill price=0 Error='No error' Native error=''",
]

# The master's own leg is NOT a copied order and must never enter the denominator.
MASTER_LINES = [
    "2026-08-05 16:47:28:122|1|32|Order='c7363d9d0ffd4fd4be0d366890b486c0/SimCT-Bulenox-2' Name='' New state='Submitted' Instrument='MNQ SEP26' Action='Sell' Limit price=0 Stop price=0 Quantity=1 Type='Market' Time in force=DAY Oco='' Filled=0 Fill price=0 Error='No error' Native error=''",
    "2026-08-05 16:47:29:196|1|32|Order='c7363d9d0ffd4fd4be0d366890b486c0/SimCT-Bulenox-2' Name='' New state='Filled' Instrument='MNQ SEP26' Action='Sell' Limit price=0 Stop price=0 Quantity=1 Type='Market' Time in force=DAY Oco='' Filled=1 Fill price=29796.75 Error='No error' Native error=''",
]

# Non-order log traffic — connection lines, executions, position updates.
NOISE_LINES = [
    "2026-08-05 12:23:10:595|1|2|Bulenox - Rithmic: Primary connection=Disconnecting, Price feed=Disconnecting",
    "2026-08-05 13:30:07:312|1|8|Execution='1447879|2601080566|2601080566' Instrument='MNQ SEP26' Account='BX-M103090050562' Exchange=Globex Price=29973.25 Quantity=1 Market position=Long Operation=Operation_Add Order='2601080566' Time='08/05/2026 13:30:06'",
    "2026-08-05 13:30:07:699|1|64|Instrument='MNQ SEP26' Account='SimCT-Bulenox-2' Average price=29968.5 Quantity=1 Market position=Long Operation=Operation_Add",
]


def verdicts_for(lines):
    return detector.evaluate(detector.parse_order_events(lines))


class ParseTests(unittest.TestCase):
    def test_ignores_non_order_lines(self) -> None:
        self.assertEqual(detector.parse_order_events(NOISE_LINES), [])

    def test_extracts_the_copier_marker_and_oco(self) -> None:
        (event,) = detector.parse_order_events(STALLED_LINES)
        self.assertTrue(event.is_copied)
        self.assertEqual(event.account, FOLLOWER)
        self.assertEqual(event.state, "Submitted")
        self.assertEqual(event.instrument, "MNQ SEP26")
        self.assertEqual(event.action, "Sell")
        self.assertEqual(event.oco, "6f9f395f51c6467692e49d709b2c8972")
        self.assertEqual(event.quantity, 1)

    def test_master_leg_is_not_a_copied_order(self) -> None:
        for event in detector.parse_order_events(MASTER_LINES):
            self.assertFalse(event.is_copied)


class EvaluateTests(unittest.TestCase):
    def test_acknowledged_order_is_not_stalled_despite_the_id_swap(self) -> None:
        """The whole point: GUID on submit, Rithmic id afterwards, same OCO."""
        verdicts = verdicts_for(HEALTHY_LINES)
        self.assertEqual(verdicts[FOLLOWER].submitted, 1)
        self.assertEqual(verdicts[FOLLOWER].acknowledged, 1)
        self.assertEqual(verdicts[FOLLOWER].stalled_count, 0)
        self.assertEqual(verdicts[FOLLOWER].ack_ratio, 1.0)

    def test_order_id_matching_alone_would_false_positive(self) -> None:
        """Guards the regression this detector exists to avoid.

        Grouping by order id sees GUID-Submitted and Rithmic-Accepted as two
        unrelated orders, so a perfectly healthy mirror reads as stalled.
        """
        events = detector.parse_order_events(HEALTHY_LINES)
        submit = next(e for e in events if e.state == "Submitted")
        later_ids = {e.order_id for e in events if e.state != "Submitted"}
        self.assertNotIn(submit.order_id, later_ids)

    def test_unacknowledged_order_is_reported_with_evidence(self) -> None:
        verdicts = verdicts_for(STALLED_LINES)
        verdict = verdicts[FOLLOWER]
        self.assertEqual(verdict.submitted, 1)
        self.assertEqual(verdict.acknowledged, 0)
        self.assertEqual(verdict.stalled_count, 1)
        self.assertEqual(verdict.ack_ratio, 0.0)
        (stalled,) = verdict.stalled
        self.assertEqual(stalled.instrument, "MNQ SEP26")
        self.assertEqual(stalled.action, "Sell")
        self.assertEqual(stalled.order_type, "Market")

    def test_master_and_noise_never_enter_the_denominator(self) -> None:
        verdicts = verdicts_for(HEALTHY_LINES + STALLED_LINES + MASTER_LINES + NOISE_LINES)
        self.assertEqual(set(verdicts), {FOLLOWER})
        self.assertEqual(verdicts[FOLLOWER].submitted, 2)
        self.assertEqual(verdicts[FOLLOWER].acknowledged, 1)
        self.assertEqual(verdicts[FOLLOWER].stalled_count, 1)

    def test_account_filter_restricts_both_numerator_and_denominator(self) -> None:
        lines = HEALTHY_LINES + STALLED_LINES + MASTER_LINES
        events = detector.parse_order_events(lines)
        self.assertEqual(detector.evaluate(events, [MASTER]), {})
        self.assertEqual(detector.evaluate(events, [FOLLOWER])[FOLLOWER].submitted, 2)

    def test_oco_less_order_is_matched_on_its_economics(self) -> None:
        """Prod, 2026-07-28 13:35:13 — a healthy stop NT submitted with ``Oco=''``.

        This pair is why the fallback key cannot be the order id: the submit is a
        GUID and the acknowledgement is Rithmic id 2595049628, so an id-keyed match
        would report a stall on the cleanest session in the whole corpus.
        """
        submit = (
            "2026-07-28 13:35:13:705|1|32|Order='e7d20a62517e40d4bc40003db517a590/BX-M103090050562'"
            " Name=' Copied' New state='Submitted' Instrument='MNQ SEP26' Action='Buy to cover'"
            " Limit price=0 Stop price=27898 Quantity=1 Type='Stop Market' Time in force=GTC"
            " Oco='' Filled=0 Fill price=0 Error='No error' Native error=''"
        )
        ack = (
            "2026-07-28 13:35:13:754|1|32|Order='2595049628/BX-M103090050562'"
            " Name=' Copied' New state='Accepted' Instrument='MNQ SEP26' Action='Buy to cover'"
            " Limit price=0 Stop price=27898 Quantity=1 Type='Stop Market' Time in force=GTC"
            " Oco='' Filled=0 Fill price=0 Error='No error' Native error=''"
        )
        self.assertEqual(verdicts_for([submit])[FOLLOWER].stalled_count, 1)
        self.assertEqual(verdicts_for([submit, ack])[FOLLOWER].stalled_count, 0)

    def test_a_different_price_is_a_different_order(self) -> None:
        """The price is what makes the OCO-less key discriminating."""
        submit = (
            "2026-07-28 13:35:13:705|1|32|Order='e7d20a62517e40d4bc40003db517a590/BX-M103090050562'"
            " Name=' Copied' New state='Submitted' Instrument='MNQ SEP26' Action='Buy to cover'"
            " Limit price=0 Stop price=27898 Quantity=1 Type='Stop Market' Time in force=GTC"
            " Oco='' Filled=0 Fill price=0 Error='No error' Native error=''"
        )
        other_price_ack = (
            "2026-07-28 13:35:13:754|1|32|Order='2595049628/BX-M103090050562'"
            " Name=' Copied' New state='Accepted' Instrument='MNQ SEP26' Action='Buy to cover'"
            " Limit price=0 Stop price=99999 Quantity=1 Type='Stop Market' Time in force=GTC"
            " Oco='' Filled=0 Fill price=0 Error='No error' Native error=''"
        )
        self.assertEqual(verdicts_for([submit, other_price_ack])[FOLLOWER].stalled_count, 1)

    def test_repeat_states_of_one_order_cannot_absolve_a_second_submit(self) -> None:
        """Accepted+Working+Filled is ONE acknowledged order, not three."""
        second_submit = STALLED_LINES[0].replace(
            "Oco='6f9f395f51c6467692e49d709b2c8972'", "Oco='24b042ad54134237b104fbe70f8e12ee'"
        ).replace("16:47:28:816", "16:48:28:816")
        verdict = verdicts_for(HEALTHY_LINES + [second_submit])[FOLLOWER]
        self.assertEqual(verdict.submitted, 2)
        self.assertEqual(verdict.acknowledged, 1)
        self.assertEqual(verdict.stalled_count, 1)

    def test_empty_input_reports_nothing_rather_than_a_clean_bill(self) -> None:
        self.assertEqual(verdicts_for([]), {})


class CliTests(unittest.TestCase):
    def _write_log(self, lines) -> str:
        import tempfile

        handle = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
        handle.write("\n".join(lines))
        handle.close()
        self.addCleanup(lambda: Path(handle.name).unlink(missing_ok=True))
        return handle.name

    def test_check_exits_nonzero_only_when_a_stall_exists(self) -> None:
        stalled_log = self._write_log(HEALTHY_LINES + STALLED_LINES)
        healthy_log = self._write_log(HEALTHY_LINES)
        argv = ["--date", "2026-08-05", "--check", "--log-file"]
        self.assertEqual(detector.main(argv + [stalled_log]), 1)
        self.assertEqual(detector.main(argv + [healthy_log]), 0)

    def test_without_check_a_stall_still_exits_zero(self) -> None:
        stalled_log = self._write_log(STALLED_LINES)
        self.assertEqual(detector.main(["--date", "2026-08-05", "--log-file", stalled_log]), 0)

    def test_fetch_command_filters_every_log_index_for_the_day(self) -> None:
        """A day with NT restarts has log.<date>.00000..00003 — all must be read."""
        captured: dict[str, object] = {}

        lines = self._fetch_with_stdout(
            "LOGS_FOUND=4\n" + "\n".join(STALLED_LINES), captured
        )
        self.assertEqual(lines, STALLED_LINES)  # the marker never reaches the parser
        script = captured["command"][2]
        self.assertIn("log.20260807.*.txt", script)
        self.assertIn("Copied", script)
        self.assertIn("*.en.txt", script)  # the duplicate localized log is excluded

    def _fetch_with_stdout(self, stdout: str, captured: dict):
        def fake_run(command, **kwargs):
            captured["command"] = command

            class Result:
                pass

            result = Result()
            result.stdout = stdout
            return result

        original = detector.subprocess.run
        detector.subprocess.run = fake_run
        try:
            return detector.fetch_log_lines("nt-windows", date(2026, 8, 7))
        finally:
            detector.subprocess.run = original

    def test_a_missing_log_day_raises_instead_of_reading_clean(self) -> None:
        """A day with no log file must never be reported as a stall-free session."""
        with self.assertRaises(RuntimeError) as caught:
            self._fetch_with_stdout("LOGS_FOUND=0", {})
        self.assertIn("refusing to report a clean session", str(caught.exception))

    def test_a_truncated_remote_command_raises(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            self._fetch_with_stdout("", {})
        self.assertIn("LOGS_FOUND", str(caught.exception))

    def test_a_present_log_with_no_copied_orders_is_not_an_error(self) -> None:
        """Prod, 2026-07-24: the log exists and the copier submitted nothing at all.

        That is a real finding (a fully unbound copier), distinct from a missing log.
        """
        self.assertEqual(self._fetch_with_stdout("LOGS_FOUND=1", {}), [])


if __name__ == "__main__":
    unittest.main()
