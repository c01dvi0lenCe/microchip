import unittest
from dataclasses import replace

from dmf.vision.shadow_barrier import Contact, Evidence, Frame, ShadowBarrier, Step


class ShadowBarrierTests(unittest.TestCase):
    def setUp(self):
        self.step = Step("run/step1", 3, "mount/checks", "contact/dev",
                         (("D1", (21, 22, 23)), ("D2", (84, 85, 86))), frozenset({"D3"}))
        self.gate = ShadowBarrier(self.step, start_ns=0, timeout_ns=4_000_000_000)

    def frame(self, i, second=Contact.SUFFICIENT):
        def obs(name, cell, contact):
            return Evidence(name, contact, frozenset({cell}), frozenset({cell, cell+1}), True,
                            self.step, i, i*125_000_000)
        return Frame(self.step, i, i*125_000_000,
                     (obs("D1", 22, Contact.SUFFICIENT), obs("D2", 85, second),
                      obs("D3", 130, Contact.NONE)), frozenset(), True, True)

    def feed(self, frame):
        return self.gate.observe(frame, now_ns=frame.received_ns+10_000_000)

    def test_fast_slow_retraction_and_reconfirmation(self):
        for i in range(1, 6):
            self.feed(self.frame(i, Contact.NONE))
        for i in range(6, 11):
            f = self.frame(i)
            self.feed(replace(f, drops=(replace(f.drops[0], contact=Contact.UNCERTAIN), *f.drops[1:])))
        self.assertFalse(self.gate.ready)
        for i in range(11, 16):
            self.feed(self.frame(i))
        self.assertTrue(self.gate.ready)
        self.feed(self.frame(16, Contact.NONE))
        self.assertFalse(self.gate.ready)
        self.assertEqual([x.kind for x in self.gate.events if x.droplet is None],
                         ["GroupReady", "GroupRevoked"])

    def test_invalid_identity_missing_wait_tail_and_conflicting_sweeps(self):
        def variants(f):
            d, other, held = f.drops
            return [replace(f, drops=(replace(d, trusted=False), other, held)),
                    replace(f, drops=(d, other)), replace(f, drops=(d, other, other)),
                    replace(f, drops=(d, other, replace(held, occupied=frozenset()))),
                    replace(f, free_next=frozenset({22})),
                    replace(f, drops=(replace(d, influence=frozenset({22, 23, 86})), other, held)),
                    replace(f, transaction_idle=False), replace(f, permit=False),
                    replace(f, drops=(d, replace(other,sdk=f.sdk-1), held)),
                    replace(f, drops=(d, other, replace(held,step=replace(self.step,context="old"))))]
        for idx in range(10):
            self.setUp()
            for i in range(1, 7):
                self.feed(variants(self.frame(i))[idx])
            self.assertFalse(self.gate.ready, idx)

    def test_silence_deadline_context_duplicates_and_old_frames(self):
        for i in range(1, 6):
            self.feed(self.frame(i))
        self.assertTrue(self.gate.ready)
        self.gate.tick(now_ns=900_000_000)
        self.assertFalse(self.gate.ready)
        self.assertFalse(self.gate.paused)
        for i in (8, 9, 11, 11, 12, 13):
            self.feed(self.frame(i))
        self.assertFalse(self.gate.ready)
        f = self.frame(14)
        self.gate.observe(f, now_ns=f.received_ns+251_000_000)
        self.assertFalse(self.gate.ready)
        self.feed(replace(self.frame(17), step=replace(self.step, epoch=99)))
        self.assertTrue(self.gate.paused)
        self.setUp()
        self.gate.tick(now_ns=4_000_000_000)
        self.assertTrue(self.gate.paused)
        self.assertFalse(self.gate.ready)

    def test_terminal_no_implicit_update_or_release(self):
        for i in range(1, 9):
            self.feed(self.frame(i))
        self.assertEqual(sum(x.kind=="GroupReady" for x in self.gate.events), 1)
        self.assertFalse(any(x.kind in ("Update", "ResourceReleased", "TaskComplete") for x in self.gate.events))
        self.assertEqual(len(set(x.event_id for x in self.gate.events)), len(self.gate.events))

    def test_fresh_return_cannot_preserve_an_already_expired_ready(self):
        for i in range(1, 6):
            self.feed(self.frame(i))
        f = self.frame(6)
        self.gate.observe(f,now_ns=f.received_ns+160_000_000)
        self.assertFalse(self.gate.ready)
        self.assertIn("previous_confirmation_expired",[e.reason for e in self.gate.events])
