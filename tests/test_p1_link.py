"""No port enumeration, hardware or sleeps tied to real AM timing."""
from __future__ import annotations

import queue
import threading
import time
import unittest

from controllers.electrode_transaction import ElectrodeTransactionClient
from controllers.p1_link import P1Link, P1Error, P1Status

GOOD = 'PG5=1:PG12=1:OVP=1:F=00:SCAN_OK=1:HV=LOCK'


class Port:
    """Serial endpoint with separately configurable commissioning responses."""
    timeout = .01
    write_timeout = .1
    is_open = True

    def __init__(self):
        self.rx = queue.Queue()
        self.sent = []
        self.probe = lambda tag: f'BP:P1M1:{tag}:{GOOD}'
        self.heartbeat = self.probe
        self.failure = None
        self.short = False
        self.confirm_off = True
        self.confirm_begin = True
        self.command_started = threading.Event()

    def reset_input_buffer(self):
        pass

    def write(self, payload):
        if not self.is_open:
            raise OSError("closed port")
        assert payload.endswith(b'\r\n')
        line = payload[:-2].decode("ascii")
        self.sent.append(line)
        kind, *args = line.split(':')
        if self.short:
            return len(payload) - 1
        if kind == 'BP?':
            self.reply(self.probe(args[-1]))
        elif kind == 'BP':
            if args[0] == 'OPEN':
                self.reply(f'ACK:BP:OPEN:{args[1]}')
            elif args[0] == 'KEEP':
                self.reply(self.heartbeat(args[1]))
        elif line == 'ALL_OFF' and self.confirm_off:
            self.reply('ACK:ALL_OFF')
        elif kind == 'BEGIN':
            self.command_started.set()
            self.seq = args[0]
            if self.confirm_begin:
                self.reply(f'ACK:{self.seq}:BEGIN')
        elif kind == 'SET':
            self.reply(f'ACK:{self.seq}:SET:{args[0]}')
        elif kind == 'BLOCK':
            self.reply(f'ACK:{self.seq}:BLOCK:{args[0]}')
        elif kind == 'COMMIT':
            self.reply(f'ACK:{self.seq}:QUEUED')
            self.reply(f'ACK:{self.seq}:APPLIED')
        return len(payload)

    def reply(self, line):
        if line is not None:
            self.rx.put((line+'\r\n').encode('ascii'))

    def readline(self, size=-1):
        if self.failure:
            raise self.failure
        try:
            return self.rx.get(timeout=.003)
        except queue.Empty:
            return b''

    def close(self):
        self.is_open = False


class P1LinkTests(unittest.TestCase):
    def setUp(self):
        self.port = Port()
        self.events = []
        self.fault = threading.Event()
        self.link = P1Link(self.port, notify=self.observe, handshake_timeout=.1,
                           heartbeat_interval=.04, heartbeat_timeout=.12)
        self.client = ElectrodeTransactionClient(self.link.send, ack_timeout_s=.04,
                                                  max_retries=1, event_observer=self.events.append)
        self.addCleanup(self.link.close)

    def observe(self, event):
        self.events.append(event)
        if event["event"] == "state_unknown":
            self.fault.set()

    def test_handshake_precedes_all_off_and_shutdown_keeps_reader_until_ack(self):
        self.assertFalse(self.link.send("SET:1:1"))
        self.link.connect(self.client)
        tag = self.port.sent[0].partition(':')[2]
        self.assertRegex(tag, r'^[0-9A-F]{8}$')
        self.assertEqual(self.port.sent[:3], [f"BP?:{tag}", f"BP:OPEN:{tag}", "ALL_OFF"])
        self.assertTrue(self.link.status.scan_ok)
        self.assertTrue(self.client.apply_changes({420: 1}).applied)
        self.assertTrue(self.link.close())
        self.assertTrue(self.link.close())
        self.assertEqual(self.port.sent[-1], "ALL_OFF")
        self.assertEqual(self.port.sent.count('ALL_OFF'), 2)
        self.assertFalse(self.port.is_open)
        self.assertFalse(self.link.reader.is_alive())

    def test_probe_rejects_legacy_and_offdiag_and_stale_replies_without_actuation(self):
        for reply in ('ACK:ALL_OFF', 'BP:' + GOOD, 'R4_OFF_ONLY', 'BP:P1M1:stale123:' + GOOD,
                      'BP:P1M2:{tag}:' + GOOD, 'BP:P1M1:{tag}:' + GOOD.replace("LOCK","ON"),
                      'BP:P1M1:{tag}:' + GOOD.replace('PG12=1','PG12=0'),
                      'BP:P1M1:{tag}:' + GOOD.replace('F=00','F=08'), None):
            with self.subTest(reply=reply):
                port = Port()
                port.probe = lambda tag: reply and reply.format(tag=tag)
                link = P1Link(port, handshake_timeout=.025)
                with self.assertRaises(P1Error):
                    link.connect(ElectrodeTransactionClient(link.send))
                self.assertFalse(port.is_open)
                self.assertEqual(len(port.sent), 1)
                self.assertTrue(port.sent[0].startswith('BP?:'))

    def test_monitor_fault_interrupts_waiter_and_never_rearms_on_all_off(self):
        self.link.connect(self.client)
        self.port.confirm_begin = False
        self.client.ack_timeout_s = 2
        results = []
        worker = threading.Thread(target=lambda: results.append(self.client.apply_changes({2: 1})))
        worker.start()
        self.assertTrue(self.port.command_started.wait(.3))
        self.port.reply("ERR:BP_FAULT")
        self.port.reply("ACK:1:APPLIED")
        worker.join(.5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(results[0].applied)
        self.assertIn('BP_FAULT', results[0].error)
        self.assertTrue(self.fault.wait(.2))
        self.assertTrue(self.client.all_off())
        self.assertFalse(self.client.apply_changes({3: 1}).applied)
        self.assertEqual(sum(x.startswith('BEGIN:') for x in self.port.sent), 1)

    def test_no_heartbeat_after_handshake_inhibits_new_frames(self):
        self.port.heartbeat = lambda tag: None
        self.link.connect(self.client)
        self.assertTrue(self.fault.wait(.6))
        self.assertFalse(self.client.apply_changes({1: 1}).applied)
        self.assertFalse(any(cmd.startswith('BEGIN:') for cmd in self.port.sent))

    def test_short_write_and_transport_exception_do_not_become_confirmed_frames(self):
        self.link.connect(self.client)
        self.port.short = True
        self.assertFalse(self.client.apply_changes({1: 1}).applied)
        self.assertTrue(self.fault.is_set())
        self.assertFalse(self.link.close())

    def test_read_failure_stops_reader_and_no_confirmed_shutdown(self):
        self.link.connect(self.client)
        self.port.failure = OSError("detached")
        self.assertTrue(self.fault.wait(.4))
        self.assertFalse(self.link.close())
        self.assertFalse(self.port.is_open)

    def test_malformed_and_partial_lines_cannot_produce_a_spurious_ack(self):
        self.link.connect(self.client)
        self.assertFalse(self.link.send("ALL_OFF\r\nSET:2:1"))
        self.assertFalse(self.link.send("HV:ON"))
        self.port.rx.put(b"ACK:1:APPLIED")
        self.assertTrue(self.fault.wait(.4))
        self.assertFalse(self.client.apply_changes({1: 1}).applied)

    def test_fault_on_keepalive_is_reported_with_latched_code(self):
        self.port.heartbeat = lambda tag: f"BP:P1M1:{tag}:" + GOOD.replace('F=00:SCAN_OK=1','F=04:SCAN_OK=0')
        self.link.connect(self.client)
        self.assertTrue(self.fault.wait(.4))
        self.assertEqual(self.link.status.faults, 4)
        self.assertFalse(self.link.status.scan_ok)
        self.assertTrue(any(e['event'] == 'backplane_status' and e.get('faults') == 4 for e in self.events))

    def test_close_interrupts_pending_transaction_before_its_timeout(self):
        self.link.connect(self.client)
        self.port.confirm_begin = False
        self.client.ack_timeout_s = 2
        result = []
        worker = threading.Thread(target=lambda: result.append(self.client.apply_changes({10: 1})))
        worker.start()
        self.assertTrue(self.port.command_started.wait(.4))
        start = time.monotonic()
        self.assertTrue(self.link.close())
        self.assertLess(time.monotonic() - start, .6)
        worker.join(.3)
        self.assertFalse(result[0].applied)
        self.assertEqual(self.port.sent[-1], "ALL_OFF")

    def test_release_timeout_retains_unknown_state(self):
        self.link.connect(self.client)
        self.port.confirm_off = False
        self.assertFalse(self.link.close())
        self.assertTrue(self.fault.wait(.1))
        self.assertFalse(self.port.is_open)

    def test_late_heartbeat_does_not_renew_session_during_a_slow_read(self):
        self.link._ttl = .025
        original = self.port.readline

        def stalled(size):
            data = original(size)
            if data.startswith(b"BP:P1M1") and any(s.startswith("BP:KEEP:") for s in self.port.sent):
                time.sleep(.045)
            return data

        self.port.readline = stalled
        self.link.connect(self.client)
        self.assertTrue(self.fault.wait(.4))
        self.assertFalse(self.link.ready)
        self.assertIn("超时", self.link.error)

    def test_unrequested_clear_ack_invalidates_the_last_confirmed_frame(self):
        self.link.connect(self.client)
        self.assertTrue(self.client.apply_changes({41: 1}).applied)
        self.port.reply("ACK:ALL_OFF")
        self.assertTrue(self.fault.wait(.3))
        self.assertFalse(self.link.ready)
        self.assertFalse(self.client.apply_changes({42: 1}).applied)
        self.assertTrue(self.link.close())

    def test_stray_idle_acks_do_not_accumulate_between_transactions(self):
        self.link.connect(self.client)
        for _ in range(100):
            self.client.feed_line("ACK:98:QUEUED")
        self.assertLess(len(self.client._messages), 2)

    def test_late_hello_cannot_begin_a_session(self):
        self.link._handshake_timeout = .015
        original = self.port.readline
        def slow_hello(size):
            time.sleep(.03)
            return original(size)
        self.port.readline = slow_hello
        with self.assertRaises(P1Error):
            self.link.connect(self.client)
        self.assertEqual(len(self.port.sent), 1)

    def test_status_and_exact_stage(self):
        self.assertFalse(ElectrodeTransactionClient._is_sequence_stage("ACK:2:BEGIN:bad", 2, {"BEGIN"}))
        self.assertFalse(P1Status.parse("BP:P1M1:ABCDEF01:" + GOOD.replace("OVP=1", "OVP=0"),
                                       "ABCDEF01").scan_ok)

    def test_compact_frame_and_sparse_deltas_are_identical_on_decode(self):
        self.link.connect(self.client)
        for ids in (range(1, 421), range(1, 421, 4), [20, 21, 400, 401, 420]):
            changes = {i: int(i % 3 == 0) for i in ids}
            start = len(self.port.sent)
            self.assertTrue(self.client.apply_changes(changes).applied)
            data = [line for line in self.port.sent[start:] if line.startswith(('SET:', 'BLOCK:'))]
            self.assertLessEqual(len(data), min(len(changes), 21))
            restored = {}
            for line in data:
                parts = line.split(':')
                if parts[0] == 'SET':
                    restored[int(parts[1])] = int(parts[2])
                else:
                    self.assertRegex(line, r"^BLOCK:[0-9]{1,2}:[0-9A-F]{5}:[0-9A-F]{5}$")
                    group, mask, value = int(parts[1]), int(parts[2], 16), int(parts[3], 16)
                    self.assertFalse(value & ~mask)
                    for bit in range(20):
                        if mask & 1 << bit:
                            restored[group * 20 + bit + 1] = int(bool(value & 1 << bit))
            self.assertEqual(restored, changes)
            if len(changes) < 21:
                self.assertTrue(all(line.startswith("SET:") for line in data))
