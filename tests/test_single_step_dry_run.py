import unittest

from validation.single_step_dry_run import run


class SingleStepProtocolTest(unittest.TestCase):
    def test_exactly_once_even_when_ack_and_poll_repeat(self):
        r=run("confirmed")
        self.assertEqual(r["protocol"],["BEGIN:1","SET:42:0","SET:43:1","COMMIT:1"])
        self.assertEqual(r["status"],"one_applied_then_stop")
        self.assertIn(r["consumed"],{e["event_id"] for e in r["visual_events"] if e["kind"]=="GroupReady"})
        self.assertFalse(r["source_released"])
        self.assertIsNone(r["physical_transport_result"])

    def test_no_transaction_on_uncertainty_retraction_or_expiry(self):
        for case in ("uncertain","retracted","expired"):
            with self.subTest(case=case):
                r=run(case)
                self.assertEqual(r["protocol"],[])
                self.assertEqual(r["status"],"protective_pause")

    def test_queued_is_not_applied_and_retries_never_start_another_step(self):
        r=run("missing_ack")
        self.assertEqual(r["status"],"protective_pause")
        self.assertFalse(r["result"]["applied"])
        self.assertEqual(r["result"]["attempts"],3)
        self.assertEqual(set(x for x in r["protocol"] if x.startswith("BEGIN")),{"BEGIN:1"})
