"""Audit fields must mean the same thing in the GUI and the experiment path."""
import csv
import json
import tempfile
import unittest
from pathlib import Path

from dmf.experiment.logging import ExperimentLogger
from dmf.recording import clock_stamp


class ExperimentJournalTests(unittest.TestCase):
    def test_confirmed_counts_do_not_infer_a_zero_or_replay_the_last_good_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            fixture = out / "map.yaml"
            fixture.write_text("{}", encoding="utf8")
            log = ExperimentLogger({"output_dir": tmp, "electrode_map": str(fixture),
                                    "segmentation": {}})
            events = [
                dict(event="backplane_status", profile="P1M1", session="AACCDDEE",
                     pg5=True, pg12=True, ovp_ok=True, faults=0, scan_ok=True),
                dict(event="all_off_confirmed"),
                dict(event="transaction_requested", request_id="A"),
                dict(event="received", request_id="A", line="ACK:1:QUEUED"),
                dict(event="applied", request_id="A", changes={1: 1, 420: 1}),
                dict(event="applied", request_id="B", changes={1: 0, 419: 1, 11: 1}),
                dict(event="state_unknown", error="timeout"),
                dict(event="applied", request_id="C", changes={10: 1}),
                dict(event="all_off_confirmed"),
                dict(event="backplane_closed", released=True),
            ]
            try:
                for e in events:
                    log.transaction_event({**e, **clock_stamp()})
            finally:
                log.close()
            with (out / "electrode_events.csv").open(encoding="utf8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([r["confirmed_count"] for r in rows],
                             ["", "0", "", "", "2", "3", "", "", "0", ""])
            self.assertEqual(json.loads(rows[5]["active_ids"]), [11, 419, 420])
            self.assertEqual(rows[7]["active_ids"], "")
            self.assertEqual(rows[0]["pg5"], "1")
            self.assertEqual(rows[4]["pg5"], "")
            self.assertEqual(rows[9]["released"], "1")
            self.assertTrue(all(r["session"] == "AACCDDEE" for r in rows))
            self.assertTrue(all(r["profile"] == "P1M1" for r in rows))
            self.assertNotIn("voltage", rows[0])
            self.assertEqual(json.loads((out / "log_schema.json").read_text())["schema_version"], 2)
