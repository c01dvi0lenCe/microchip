"""Exercise the real Tk controls against the matching C adapter on process pipes.

No COM device, MVS camera, debugger or board is used. Run with assertions enabled.
The adapter uses synthetic ADC inputs. Elapsed simulated times are not measurements.
"""
from __future__ import annotations

import argparse
import csv
from pathlib import Path
import runpy
import tempfile
import time
import tkinter as tk
from unittest.mock import patch

from main import STM32MatrixController
from validation.p1_pair import PipePort


class PowerPipe(PipePort):
    def write(self, payload):
        if b":POLL:" in payload:
            self.inject("@ms 170")
        return super().write(payload)


def exercise(executable, directory, checkpoint=lambda name, app: None):
    port = PowerPipe(executable)
    root = tk.Tk()
    root.withdraw()
    app = None
    try:
        with patch("serial.tools.list_ports.comports", return_value=[]):
            app = STM32MatrixController(root, operator_only=True)
        app.backplane_log_root = directory
        app.port_combobox.set("PIPE")
        ui = app.power_panel

        def wait(check, timeout=6.):
            limit = time.monotonic() + timeout
            while time.monotonic() < limit:
                root.update()
                if check():
                    return
                time.sleep(.006)
            raise AssertionError((ui.summary.get(), ui.reason.get(), port.commands[-3:]))

        def run_condition():
            return app.ser and app.ser.power and app.ser.power.state == "RUN" and "双路运行" in ui.summary.get()

        def accept(v):
            ui.bus.set(str(v))
            wait(lambda: ui.action["state"] == "normal")
            ui.action.invoke()
            assert ui.confirm["state"] == "normal"
            ui.confirm.invoke()

        ui.bus.set("300")
        checkpoint("disconnected", app)
        with patch("serial.Serial", return_value=port), patch("tkinter.messagebox.showerror"):
            app.toggle_connection()
        assert app.is_connected
        wait(lambda: ui.action["state"] == "normal")
        assert not any(b":START:" in x for x in port.commands)
        checkpoint("ready", app)
        ui.action.invoke()
        checkpoint("review", app)
        ui.cancel.invoke()
        assert not any(b":START:" in x for x in port.commands)
        accept(300)
        wait(lambda: "升压" in ui.summary.get())
        wait(run_condition)
        checkpoint("run", app)
        assert app.ser.power.bus == 300 and app.ser.power.bridge
        assert abs(app.ser.power.main_mv - 300000) <= 3500
        assert abs(app.ser.power.ito_mv - 150000) <= 1750
        assert app._apply_manual_electrode_changes({1: 1, 420: 1})
        wait(lambda: app.ser.power and not app.ser.power.clear)
        ui.bus.set("240")
        assert ui.action["state"] == "disabled"
        assert app._apply_manual_electrode_changes({1: 0, 420: 0})
        accept(240)
        wait(lambda: "调压" in ui.summary.get())
        assert not app.ser.power.bridge
        wait(run_condition)
        assert app.ser.power.bus == 240
        accept(320)
        wait(lambda: "调压" in ui.summary.get())
        wait(run_condition)
        assert app.ser.power.bus == 320
        port.inject("@edge 7")
        wait(lambda: ui.reset["state"] == "normal")
        checkpoint("fault", app)
        assert app.ser.power.state == "FAULT" and not app.ser.power.bridge
        ui.reset.invoke()
        wait(lambda: ui.action["state"] == "normal")
        assert app.ser.power.state == "OFF"
        accept(200)
        wait(lambda: "升压" in ui.summary.get())
        app.btn_reset.invoke()
        wait(lambda: app.ser.power and app.ser.power.ready)
        assert app.ser.power.state == "OFF"
        port.inject("@ref 0")
        wait(lambda: not app.ser.power.valid and ui.action["state"] == "disabled")
        checkpoint("invalid", app)
        app.toggle_connection()
        assert port.commands[-1] == b"ALL_OFF\r\n" and not app.is_connected
        assert sum(b":START:" in x for x in port.commands) == 2
        assert sum(b":TUNE:" in x for x in port.commands) == 2
        print("PASS Tk -> CRLF -> C -> synthetic ADC -> Tk. No physical I/O.")
        path, = directory.glob("*.csv")
        with path.open(encoding="utf8", newline="") as f:
            rows = list(csv.DictReader(f))
        states = {e["state"] for e in rows if e["event"] == "power_status"}
        assert states == {"OFF", "RAMP", "RUN", "TUNE", "FAULT"}, states
        assert {e["profile"] for e in rows} == {"P2H1"}
        assert {e["bus"] for e in rows if e["state"] == "RUN"} == {"300", "240", "320"}
        assert any(e["valid"] == "0" and e["main_mv"] == e["ito_mv"] == "" for e in rows)
        assert [e["confirmed_count"] for e in rows if e["event"] == "applied"] == ["2", "0"]
        assert rows[-1]["released"] == "1"
        print("PASS 2:1, readback, matrix interlock, cancel, up/down, OVP, reset, ALL_OFF, invalid reference and CSV.")
    finally:
        if app is not None:
            app.on_close()
        else:
            root.destroy()
        port.close()


def main():
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firmware", required=True, type=Path, help="Trusted paired firmware checkout")
    helper = parser.parse_args().firmware.resolve() / "tests/test_p2_power.py"
    with tempfile.TemporaryDirectory() as tmp:
        executable = Path(tmp) / "adapter.exe"
        runpy.run_path(str(helper))["build"](executable)
        exercise(executable, Path(tmp))


if __name__ == "__main__":
    main()
