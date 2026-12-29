import unittest
from controllers.complementary_pair import ComplementaryPair


class PairTests(unittest.TestCase):
    def test_all_pairs_in_phase_with_equal_dwell_from_ack(self):
        p=ComplementaryPair([(44,45),(411,387)],250)
        for k in range(4):
            phase=k%2+1
            self.assertEqual(p.next_request(k),phase)
            self.assertIsNone(p.next_request(k+.4))
            p.applied(phase,k+.5)
            self.assertIsNone(p.next_request(k+.749))
            self.assertEqual(p.expected,({44,411} if phase==1 else {45,387}))
        p.request_stop();self.assertEqual(p.next_request(3.75),0)
        self.assertEqual(p.changes(0),dict.fromkeys([44,45,411,387],0))
        p.applied(0,4);self.assertTrue(p.complete)

    def test_manual_changes_respect_limit_and_do_not_reset_clock(self):
        p=ComplementaryPair([(101,102)],100,range(1,50))
        p.next_request(0);p.applied(1,1);deadline=p.deadline
        self.assertFalse(p.enqueue(101,set()))
        self.assertFalse(p.enqueue(80,set()));self.assertIsNone(p.next_manual(set()))
        self.assertTrue(p.enqueue(2,set()));intent=p.next_manual(set())
        self.assertFalse(p.enqueue(2,set()))
        p.manual_applied(dict(intent.changes));self.assertNotIn(2,p.expected)
        self.assertTrue(p.enqueue(80,set()));p.manual_applied(dict(p.next_manual(set()).changes))
        self.assertIn(80,p.expected);self.assertEqual(p.deadline,deadline)
        self.assertTrue(p.enqueue(1,set()));p.request_stop();self.assertIsNone(p.next_manual(set()))

    def test_invalid_groups_or_timing_are_rejected(self):
        for pairs in ([],[(20,21)],[(1,22)],[(1,1)],[(0,1)],[(420,421)],[(1,2),(2,3)]):
            with self.subTest(pairs=pairs),self.assertRaises(ValueError):ComplementaryPair(pairs,100)
        for ms in (99,60001,1.1):
            with self.assertRaises(ValueError):ComplementaryPair([(21,22)],ms)
