"""Use the real operator controllers with an in-memory P1 serial endpoint."""
import csv
import gc
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from main import STM32MatrixController
from tests.test_p1_link import Port


class P1OperatorTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = tk.Tk()
        self.root.withdraw()
        self.port = Port()
        guard = patch("serial.Serial", return_value=self.port)
        guard.start()
        self.addCleanup(guard.stop)
        with patch("serial.tools.list_ports.comports", return_value=[]):
            self.app = STM32MatrixController(self.root, operator_only=True)
        self.app.backplane_log_root = Path(self.tmp.name)
        self.app.port_combobox.set("MOCK")
        self.app.toggle_connection()
        self.assertTrue(self.app.is_connected)
        self.assertIn("PG12=1", self.app.connection_badge.cget("text"))

    def tearDown(self):
        if self.app:
            self.app.on_close()
        self.app = self.root = None

    def test_paired_build_remains_visible_even_without_a_port(self):
        self.assertIn("P1M1", self.root.title())
        self.assertIn("高压请求锁定", self.app.connection_badge.cget("text"))
        self.app.toggle_connection()
        self.assertIn("P1M1", self.app.connection_badge.cget("text"))
        self.assertIn("背板", self.app.title_label.cget("text"))
        gc.collect()

    def test_acknowledged_frame_and_explicit_disconnect_are_auditable(self):
        a = self.app
        self.assertTrue(a._apply_manual_electrode_changes({2: 1}))
        self.assertTrue(a.buttons[2]['state'])
        a.toggle_connection()
        self.assertFalse(a.is_connected)
        self.assertFalse(a.hardware_state_uncertain)
        self.assertFalse(a.buttons[2]['state'])
        self.assertEqual(self.port.sent[-1], "ALL_OFF")
        path, = Path(self.tmp.name).glob("*.csv")
        with path.open(encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["profile"], "P1M1")
        self.assertEqual(rows[0]["pg5"], "1")
        self.assertEqual(rows[0]["faults"], "0")
        self.assertNotIn("voltage", rows[0])
        self.assertIn("applied", [row["event"] for row in rows])
        self.assertEqual([row["confirmed_count"] for row in rows if row["event"] == "applied"], ["1"])
        self.assertEqual({row["session"] for row in rows}, {rows[0]["session"]})
        self.assertEqual({row["profile"] for row in rows}, {"P1M1"})
        self.assertEqual(rows[-1]["released"], "1")
        self.assertTrue(all(row["host_utc_ns"] for row in rows))

    def test_close_waits_for_release_before_destroy(self):
        self.app.on_close()
        self.app = None
        self.assertFalse(self.port.is_open)
        self.assertEqual(self.port.sent[-1], "ALL_OFF")

    def test_external_sync_does_not_repaint_and_disables_sending(self):
        a = self.app
        self.port.reply("SYNC:350:1")
        end = time.monotonic() + 1.5
        while a.is_connected and time.monotonic() < end:
            self.root.update()
            time.sleep(.005)
        self.assertFalse(a.is_connected)
        self.assertTrue(a.hardware_state_uncertain)
        self.assertFalse(a.buttons[350]["state"])
        self.assertFalse(a._apply_manual_electrode_changes({2: 1}))
        self.assertFalse(any(line.startswith("BEGIN:") for line in self.port.sent))

    def test_disconnect_without_ack_is_not_rendered_as_clear(self):
        a = self.app
        self.assertTrue(a._apply_manual_electrode_changes({2: 1}))
        self.port.confirm_off = False
        a.electrode_transactions.ack_timeout_s = .02
        a.toggle_connection()
        self.assertTrue(a.buttons[2]["state"])
        self.assertTrue(a.hardware_state_uncertain)
        self.assertFalse(a.electrode_event_stream.known)
        self.assertIn("待核查", a.connection_badge.cget("text"))
