"""Offline cross-repository test. No actual port, camera, JTAG or board.

Run from the host repository:
    python -m validation.p1_pair --firmware ../DropLet-code
Use the matching trusted firmware checkout. Its test helper builds a temporary
native executable with fake registers. No firmware source is copied here.
"""
from __future__ import annotations

import argparse
import csv
from pathlib import Path
import queue
import runpy
import subprocess
import tempfile
import threading
from unittest.mock import patch

import serial

from controllers.electrode_transaction import ElectrodeTransactionClient
from controllers.p1_link import P1Link
from dmf.experiment.actuator import SerialTransport
from dmf.p1_journal import P1Journal


class PipePort:
    """Bidirectional process pipes. Feed the MCU parser the original CRLF bytes."""

    write_timeout = .3
    timeout = .025

    def __init__(self, executable):
        self.commands = []
        self.schedule_scan = True
        self.is_open = True
        self.process = subprocess.Popen(
            [str(executable)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._input = queue.Queue()
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._pump, name="native replay", daemon=True)
        self._reader.start()

    def _pump(self):
        for line in self.process.stdout:
            self._input.put(line.rstrip(b"\r\n") + b"\r\n")

    def reset_input_buffer(self):
        assert self._input.empty(), "unexpected bytes before handshake"

    def _command(self, command):
        self.process.stdin.write(command.encode("ascii") + b"\n")
        self.process.stdin.flush()

    def inject(self, command):
        with self._lock:
            self._command(command)

    def write(self, payload):
        assert payload.endswith(b"\r\n"), repr(payload)
        with self._lock:
            self.commands.append(payload)
            self._command("@raw " + payload.hex())
            if self.schedule_scan and payload.startswith(b"COMMIT:"):
                self._command("@rows 20")
        return len(payload)

    def readline(self, size=-1):
        try:
            return self._input.get(timeout=.005)
        except queue.Empty:
            return b""

    def close(self):
        if not self.is_open:
            return
        self.is_open = False
        self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise
        finally:
            self._reader.join(timeout=1)
            self.process.stdout.close()
            error = self.process.stderr.read()
            self.process.stderr.close()
        assert not self.process.returncode, error


def operator_check(executable, root):
    queued, heartbeat = threading.Event(), threading.Event()
    counts, results = [], []
    path = root / "journal.csv"
    journal = P1Journal(path)
    port = PipePort(executable)

    def observe(event):
        journal.append(event)
        if event["event"] == "received" and event["line"].endswith(":QUEUED"):
            queued.set()
        if event["event"] == "backplane_status":
            heartbeat.set()

    link = P1Link(port, notify=observe, heartbeat_interval=.075, heartbeat_timeout=.75)
    client = ElectrodeTransactionClient(link.send, event_observer=observe,
                                        max_retries=1, ack_timeout_s=.6)
    try:
        link.connect(client)
        heartbeat.clear()
        cases = [{1: 1, 400: 1, 401: 1, 420: 1}, {1: 0, 304: 1},
                 dict.fromkeys(range(1, 421), 1), dict.fromkeys(range(1, 421), 0), {}]
        for changes in cases:
            start = len(port.commands)
            result = client.apply_changes(changes)
            assert result.applied, result
            count = sum(not cmd.startswith(b"BP:") for cmd in port.commands[start:])
            counts.append((len(changes), count))
        assert counts == [(4, 6), (2, 4), (420, 23), (420, 23), (0, 2)], counts
        assert client.all_off()
        assert heartbeat.wait(1.5), "no fresh status from the C monitor"
        print("Matrix updates (addresses, commands)", counts)

        # Pause simulated scanning so this commit can only reach QUEUED.
        port.schedule_scan = False
        queued.clear()
        worker = threading.Thread(target=lambda: results.append(client.apply_changes({150: 1})))
        worker.start()
        assert queued.wait(1), "never reached QUEUED"
        port.inject("@pins 6")
        worker.join(1)
        assert not worker.is_alive() and len(results) == 1
        assert not results[0].applied and "BP_FAULT" in results[0].error, results
        assert not client.apply_changes({152: 1}).applied
        assert link.close() and port.commands[-1] == b"ALL_OFF\r\n"
    finally:
        link.close()
        port.close()
        assert not journal.close()
    with path.open(encoding="utf8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["confirmed_count"] for row in rows if row["event"] == "applied"] == [
        "4", "4", "420", "0", "0"
    ]
    assert rows[-1]["released"] == "1"
    assert len({row["session"] for row in rows}) == 1
    print("Fault after QUEUED blocked APPLIED and further writes. Journal replay passed.")


def experiment_check(executable, expire):
    cfg = {"serial": {"port": "P1_PIPE_ONLY", "baudrate": 115200, "ack_timeout_s": .45,
                      "command_timeout_s": 1., "max_retries": 1}}
    expired = threading.Event()

    def observe(event):
        if event["event"] == "state_unknown":
            expired.set()

    cfg["_transaction_observer"] = observe
    port = PipePort(executable)
    with patch.object(serial, "Serial", return_value=port):
        try:
            transport = SerialTransport(cfg)
            try:
                assert transport.apply({1: 1, 420: 1})[1]
                assert transport.last_applied_monotonic_ns is not None
                if expire:
                    port.inject("@tick 3000")
                    assert expired.wait(1)
                    assert "BP_LINK" in transport.error, transport.error
                    assert not transport.apply({11: 1})[1]
                else:
                    assert transport.apply({1: 0, 420: 0})[1]
                    assert transport.release()
            finally:
                assert transport.close()
        finally:
            port.close()
    print("Experiment", "expired session blocked" if expire else "apply and release confirmed")


def main():
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firmware", required=True, type=Path,
                        help="Matching trusted P1M1 firmware checkout")
    helper = parser.parse_args().firmware.resolve() / "tests" / "test_native_monitor.py"
    if not helper.is_file():
        parser.error("P1M1 test helper missing. Verify the checkout and branch.")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        executable = root / "monitor.exe"
        runpy.run_path(str(helper))["build"](executable)
        operator_check(executable, root)
        experiment_check(executable, expire=False)
        experiment_check(executable, expire=True)
    print("PASS (host pipes + C code on register doubles; no hardware measurements)")


if __name__ == "__main__":
    main()
