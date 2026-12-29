"""The practice window must be unable to select a serial port."""
import gc
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from tests.test_dual_power import PowerPort
from validation.dual_preview import Practice


class OfflinePractice(unittest.TestCase):
    def test_only_process_pipes_manual_actions_and_no_automatic_restart(self):
        gc.collect()
        root = tk.Tk()
        root.withdraw()
        port = PowerPort()
        with patch("serial.Serial", side_effect=AssertionError("real port")), \
             patch("serial.tools.list_ports.comports", side_effect=AssertionError("device enumeration")), \
             patch("validation.dual_preview.PowerPipe", return_value=port):
            try:
                app = Practice(root, "fake")
                self.assertIn("离线", root.title())

                def wait(condition):
                    until = time.monotonic() + 2
                    while time.monotonic() < until:
                        root.update()
                        if condition():
                            return
                        time.sleep(.008)
                    self.fail("no update in practice panel")

                p = app.panel
                wait(lambda: p.action["state"] == "normal")
                self.assertEqual(p.ito.get(), "150")
                self.assertFalse(any(":START:" in line for line in port.sent))
                p.action.invoke()
                p.confirm.invoke()
                wait(lambda: "升压" in p.summary.get())
                port.state = "RUN"
                wait(lambda: "双路运行" in p.summary.get())
                self.assertEqual(app.readouts[0].get(), "297.0 V")
                self.assertEqual(app.readouts[1].get(), "149.4 V")
                app.stop()
                wait(lambda: "请求已关" in p.summary.get())
                self.assertEqual(sum(":START:" in x for x in port.sent), 1)
                app.close()
            finally:
                if port.is_open:
                    port.close()
                    root.destroy()
