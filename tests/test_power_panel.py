"""Tk + operator + journal, using an in-memory backplane only."""
import csv
import gc
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from main import STM32MatrixController
from tests.test_dual_power import PowerPort


class PanelTest(unittest.TestCase):
    def setUp(self):
        gc.collect()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = Path(tmp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.port = PowerPort()
        with patch("serial.tools.list_ports.comports", return_value=[]):
            self.app = STM32MatrixController(self.root, operator_only=True)
        self.app.backplane_log_root = self.logs
        self.app.port_combobox.set("MOCK")
        self.addCleanup(self.app.on_close)
        self.assertTrue(hasattr(self.app, "power_panel"))
        self.panel = self.app.power_panel
        self.assertEqual(self.panel.action["state"], "disabled")
        self.panel.bus.set("240")
        with patch("serial.Serial", return_value=self.port):
            self.app.toggle_connection()
        self.wait(lambda: self.panel.action["state"] == "normal")

    def wait(self, condition):
        end = time.monotonic() + 2.
        while time.monotonic() < end:
            self.root.update()
            if condition():
                return
            time.sleep(.01)
        self.fail("no matching Tk update")

    def test_edit_cancel_confirm_and_journal(self):
        p = self.panel
        self.assertIn("P2H1", self.root.title())
        self.assertIn("120", p.ito.get())
        p.bus.set("301")
        self.assertEqual(p.action["state"], "disabled")
        p.bus.set("300")
        self.assertIn("150", p.ito.get())
        p.action.invoke()
        p.cancel.invoke()
        self.assertFalse(any(":START:" in line for line in self.port.sent))
        p.action.invoke()
        p.confirm.invoke()
        self.wait(lambda: "升压" in p.summary.get())
        self.port.state = "RUN"
        self.wait(lambda: "297.0" in p.summary.get())
        self.assertIn("149.4", p.summary.get())
        p.bus.set("260")
        p.action.invoke()
        p.confirm.invoke()
        self.wait(lambda: "调压" in p.summary.get())
        self.app.btn_reset.invoke()
        self.wait(lambda: self.port.target == 0 and "请求已关" in p.summary.get())
        self.app.toggle_connection()
        self.assertFalse(self.app.is_connected)
        self.assertEqual(p.action["state"], "disabled")
        self.assertNotIn("297.0", p.summary.get())
        path, = self.logs.glob("*.csv")
        with path.open(encoding="utf-8", newline="") as f:
            records = list(csv.DictReader(f))
        self.assertTrue(all(r["profile"] == "P2H1" for r in records))
        self.assertEqual([x["operation"] for x in records if x["event"] == "power_request"],
                         ["START", "TUNE"])
        run = next(r for r in records if r["state"] == "RUN")
        self.assertEqual((run["bus"], run["ito_target_v"], run["main_mv"], run["ito_mv"]),
                         ("300", "150", "297000", "149400"))
        self.assertTrue(all(r["host_utc_ns"] for r in records))

    def test_fault_reset_never_restarts(self):
        self.port.fault = 1
        self.port.state = "FAULT"
        self.port.revision += 1
        self.wait(lambda: self.panel.reset["state"] == "normal")
        self.assertIn("过压", self.panel.summary.get())
        self.panel.reset.invoke()
        self.wait(lambda: self.panel.action["state"] == "normal")
        self.assertFalse(any(":START:" in line for line in self.port.sent))

    def test_off_cancels_in_progress_confirmation(self):
        p = self.panel
        p.action.invoke()
        self.app.reset_all()
        p.confirm.invoke()
        self.wait(lambda: p.action["state"] == "normal")
        self.assertFalse(any(":START:" in line for line in self.port.sent))

    def test_pending_ramp_blocks_matrix_edits_without_losing_link(self):
        p = self.panel
        p.action.invoke()
        p.confirm.invoke()
        self.wait(lambda: "升压" in p.summary.get())
        self.assertTrue(self.app._open_loop_state_rejection(set()))
        self.assertFalse(self.app._apply_manual_electrode_changes({1: 1}))
        self.assertTrue(self.app.ser.ready)
        self.assertFalse(any(x.startswith("BEGIN:") for x in self.port.sent))
        self.port.state = "RUN"
        self.wait(lambda: "双路运行" in p.summary.get())
        self.assertFalse(self.app._open_loop_state_rejection(set()))
        self.assertTrue(self.app._apply_manual_electrode_changes({1: 1}))
        self.app.reset_all()
        self.wait(lambda: "请求已关" in p.summary.get())
