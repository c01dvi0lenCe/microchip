import unittest

from controllers.zju_global import load_plan, ZjuSequence, THROATS, FIRST, SECOND
from dmf.vision.reservoir_watch import outlet_cells


class RearmTests(unittest.TestCase):
    def setUp(self):
        self.plan=load_plan()
        self.seq=ZjuSequence(self.plan,.1)
        for k in range(2):
            cmd=self.seq.next_request(k,manual_step=bool(k))
            self.seq.applied(cmd,k)

    def test_dual_overlap_requires_a_full_second_after_ack(self):
        self.assertIsNone(self.seq.next_request(1.999,True))
        self.assertIsNotNone(self.seq.next_request(2,True))

    def test_ack_clock_and_one_click_runs_only_one_phase(self):
        s=self.seq
        first=s.next_request(2,True)
        self.assertEqual(first.active,set(THROATS.values())|set(FIRST.values())|set(SECOND.values()))
        self.assertIsNone(s.next_request(5,True))
        s.applied(first,6)
        self.assertEqual(s.index,2)
        self.assertIsNone(s.next_request(6.999,True))
        rearm=s.next_request(7)
        self.assertFalse(rearm.active-first.active)
        self.assertEqual(first.active-rearm.active,set(FIRST.values()))
        self.assertIsNone(s.next_request(8,True))
        s.applied(rearm,8.2)
        self.assertEqual(s.index,3)
        self.assertIsNone(s.next_request(100))

    def test_stop_and_suspend_during_delay(self):
        s=self.seq;s.applied(s.next_request(2,True),2.1)
        s.suspended=True
        self.assertIsNone(s.next_request(5))
        s.suspended=False
        s.stop()
        self.assertIsNone(s.next_request(20,True))

    def test_every_dispense_has_exactly_one_delayed_rearm(self):
        from collections import Counter
        s=ZjuSequence(self.plan,.1);counts=Counter()
        for k in range(self.plan.length):
            now=k*4
            command=s.next_request(now,True)
            s.applied(command,now+.1)
            if s.transfer_ack_at is not None:
                self.assertNotIn(405,command.active)
                self.assertNotIn(406,command.active)
                self.assertEqual(self.plan.electrical_stages(k)[1][1],1.0)
                self.assertIsNone(s.next_request(now+1.099))
                restore=s.next_request(now+1.101)
                self.assertFalse(restore.active-command.active)
                pools=self.plan.finishing_at(k)
                self.assertEqual(command.active-restore.active,{FIRST[p] for p in pools})
                self.assertEqual(command.active,self.plan.electrical_stages(k)[0][2])
                for p in pools:
                    throat,first,_=outlet_cells(p)
                    self.assertIn(throat,self.plan.active_at(k-1))
                    self.assertTrue({throat,first,SECOND[p]}<=command.active)
                    self.assertTrue({throat,SECOND[p]}<=restore.active)
                    self.assertFalse({p,first}&restore.active)
                counts.update(pools)
                s.applied(restore,now+1.2)
            self.assertEqual(s.index,k+1)
        self.assertEqual(counts,{402:5,404:5,408:5,412:5,414:5,416:5})
