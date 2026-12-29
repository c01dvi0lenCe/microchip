"""Offline operator controls. Never open a physical serial port."""
import binascii
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from controllers.electrode_transaction import ElectrodeTransactionClient
from controllers.p1_link import P1Error
from controllers.dual_link import OperatorLink
from controllers.dual_power import PowerStatus, Setpoint
from tests.test_p1_link import Port, GOOD


def frame(text):
    return f"{text}*{binascii.crc_hqx(text.encode('ascii'), 0xffff):04X}"


class PowerPort(Port):
    """Independent wire peer. Distinguishes RAMP from RUN and ack from readback."""
    def __init__(self):
        super().__init__()
        self.probe = lambda tag: f"BP:P2H1:{tag}:" + GOOD.replace("LOCK", "PAIR")
        self.state = "OFF"
        self.target = self.hz = self.fault = 0
        self.revision = 1
        self.valid = True
        self.return_hv = True
        self.corrupt = lambda x: x

    def write(self, payload):
        if payload == b"ALL_OFF\r\n":
            self.revision += 1
            self.target = self.hz = 0
            if not self.fault:
                self.state = "OFF"
        if not payload.startswith(b"HV:"):
            return super().write(payload)
        text = payload[:-2].decode("ascii")
        assert payload.endswith(b"\r\n") and frame(text.split("*")[0]) == text
        self.sent.append(text)
        _, tag, seq, op, rev, bus, hz = text.split("*")[0].split(":")
        if op != "POLL":
            assert int(rev, 16) == self.revision
            self.revision += 1
            if op == "RESET":
                self.fault, self.state = 0, "OFF"
            else:
                self.target, self.hz = int(bus), int(hz)
                self.state = "RAMP" if op == "START" else "TUNE"
        run = int(self.state == "RUN")
        volts = self.target * run
        ready = int(self.valid and self.state in ("OFF", "FAULT"))
        data = (f"HV:{tag}:{seq}:OK:{self.revision:08X}:{self.state}:{self.fault}:"
                f"{self.target}:{self.hz}:{volts * 990}:{volts * 498}:"
                f"{run * 2100}:{run * 2300}:{3300 if self.valid else 0}:"
                f"{int(self.valid)}:{ready}:{run}:7:1:1")
        if self.return_hv:
            self.reply(self.corrupt(frame(data)))
        return len(payload)


def wait_for(test, timeout=1.0):
    end = time.monotonic() + timeout
    while not test():
        if time.monotonic() > end:
            raise AssertionError("waiting for condition")
        time.sleep(.003)


class LinkedControl(unittest.TestCase):
    def connect(self, port=None):
        self.events = []
        self.port = port or PowerPort()
        self.link = OperatorLink(self.port, notify=self.events.append, heartbeat_interval=.02,
                                 heartbeat_timeout=.15, handshake_timeout=.2)
        self.client = ElectrodeTransactionClient(self.link.send, ack_timeout_s=.05, max_retries=0)
        self.link.connect(self.client)
        self.addCleanup(self.link.close)
        if self.link.profile == "P2H1":
            wait_for(lambda: self.link.power is not None)

    def test_one_input_only(self):
        self.assertEqual(Setpoint(300, 300).ito_v, 150)
        for voltage, hz in [(400, 300), (0, 300), (301, 300), (True, 300), (40, 99),
                            (40, 1001), (40.0, 300), ("300", 300)]:
            with self.assertRaises(ValueError):
                Setpoint(voltage, hz)

    def test_operator_keeps_p1_strictly_locked(self):
        self.connect(Port())
        self.assertEqual(self.link.profile, "P1M1")
        with self.assertRaises(P1Error):
            self.link.request_power("START", 1, Setpoint(300, 300))
        self.assertFalse(any(x.startswith("HV:") for x in self.port.sent))

    def test_no_implicit_start_or_raw_bypass_and_no_restoration(self):
        self.connect()
        self.assertEqual(self.link.profile, "P2H1")
        self.assertFalse(self.link.send("HV:START"))
        self.assertFalse(self.link.send("HV:SET:150:300:300"))
        self.assertTrue(self.client.apply_changes({5: 1}).applied)
        self.assertFalse(any(":START:" in x for x in self.port.sent))
        self.assertTrue(self.link.close(released=True))
        self.assertEqual(self.port.sent[-1], "ALL_OFF")

    def test_manual_start_tune_and_stop(self):
        self.connect()
        self.link.request_power("START", self.link.power.revision, Setpoint(300, 300))
        wait_for(lambda: self.link.power and self.link.power.state == "RAMP")
        self.assertFalse(self.link.power.bridge)
        self.port.state = "RUN"
        wait_for(lambda: self.link.power.bridge)
        self.assertEqual(self.link.power.main_mv, 297000)
        self.assertEqual(self.link.power.ito_mv, 149400)
        self.link.request_power("TUNE", self.link.power.revision, Setpoint(260, 300))
        wait_for(lambda: self.link.power and self.link.power.state == "TUNE")
        self.assertEqual(self.link.power.bus, 260)
        self.assertTrue(self.client.all_off())
        wait_for(lambda: self.link.power and self.link.power.state == "OFF")
        self.assertEqual(sum(":START:" in x for x in self.port.sent), 1)
        self.assertEqual(sum(":TUNE:" in x for x in self.port.sent), 1)
        self.assertTrue(any(e.get("main_mv") == 297000 for e in self.events))

    def test_invalid_reference_or_changed_confirmation_rejected(self):
        port = PowerPort()
        port.valid = False
        self.connect(port)
        with self.assertRaises(P1Error):
            self.link.request_power("START", self.link.power.revision, Setpoint(200, 300))
        self.port.valid = True
        wait_for(lambda: self.link.power.ready)
        old = self.link.power.revision
        self.client.all_off()
        wait_for(lambda: self.link.power and self.link.power.revision != old)
        with self.assertRaises(P1Error):
            self.link.request_power("START", old, Setpoint(200, 300))
        self.assertFalse(any(":START:" in x for x in port.sent))

    def test_corrupted_telemetry_stops_and_expires(self):
        self.connect()
        self.port.corrupt = lambda x: x.replace(":3300:", ":3301:")
        wait_for(lambda: self.link.error)
        self.assertFalse(self.link.ready)
        self.assertIsNone(self.link.power)
        wait_for(lambda: self.port.sent[-1] == "ALL_OFF")

    def test_lost_start_ack_does_not_retry(self):
        self.connect()
        self.port.return_hv = False
        self.link.request_power("START", self.link.power.revision, Setpoint(160, 300))
        wait_for(lambda: self.link.error)
        self.assertEqual(sum(":START:" in x for x in self.port.sent), 1)
        self.assertFalse(self.link.ready)
        self.assertIn("ALL_OFF", self.port.sent[4:])

    def test_close_ignores_cached_release(self):
        self.connect()
        self.link.request_power("START", self.link.power.revision, Setpoint(180, 300))
        wait_for(lambda: self.link.power and self.link.power.state == "RAMP")
        self.assertTrue(self.link.close(released=True))
        self.assertEqual(self.port.sent[-1], "ALL_OFF")
        self.assertIsNone(self.link.power)

    def test_no_lease_if_operator_window_stops_responding(self):
        self.connect()
        self.link.request_power("START", self.link.power.revision, Setpoint(220, 300))
        wait_for(lambda: self.link.power and self.link.power.state == "RAMP")
        self.link._ui_tick = time.monotonic() - 2
        wait_for(lambda: self.link.error)
        self.assertEqual(self.port.sent[-1], "ALL_OFF")
        self.assertFalse(self.link.ready)

    def test_implausible_run_even_with_correct_checksum_is_rejected(self):
        self.connect()
        self.link.request_power("START", self.link.power.revision, Setpoint(220, 300))
        wait_for(lambda: self.link.power and self.link.power.state == "RAMP")
        self.port.corrupt = lambda x: frame(x.split("*")[0].replace(":217800:", ":117800:"))
        self.port.state = "RUN"
        wait_for(lambda: self.link.error or self.link.power and self.link.power.bridge)
        self.assertFalse(self.link.ready)
        self.assertEqual(self.port.sent[-1], "ALL_OFF")

    def test_wrong_revision_cannot_confirm_a_start(self):
        self.connect()
        self.port.corrupt = lambda x: frame(x.split("*")[0].replace(":00000003:RAMP:", ":00000002:RAMP:"))
        self.link.request_power("START", self.link.power.revision, Setpoint(220, 300))
        wait_for(lambda: self.link.error or self.link.power and self.link.power.state == "RAMP")
        self.assertFalse(self.link.ready)
        self.assertEqual(self.port.sent[-1], "ALL_OFF")

    def test_unexpected_run_after_handshake_stops_session(self):
        self.connect()
        self.port.target, self.port.hz = 160, 300
        self.port.state = "RUN"
        wait_for(lambda: self.link.error)
        self.assertEqual(self.port.sent[-1], "ALL_OFF")
        self.assertFalse(self.link.ready)

    def test_worker_emergency_does_not_wait_for_the_transaction_lock(self):
        self.connect()
        self.link.request_power("START", self.link.power.revision, Setpoint(200, 300))
        wait_for(lambda: self.link.power and self.link.power.state == "RAMP")
        with self.client._transaction_lock:
            self.link.emergency("stop")
            self.assertEqual(self.port.sent[-1], "ALL_OFF")
            self.assertIsNone(self.link.power)
            self.assertFalse(self.link.ready)
