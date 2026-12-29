import unittest

from controllers.zju_global import load_plan, ZjuSequence, POOLS
from controllers.zju_live_phase import match_phase


class PhaseTests(unittest.TestCase):
    def setUp(self):
        self.plan=load_plan()

    def test_operator_caps_for_plan_and_independent_boundaries(self):
        from types import SimpleNamespace
        from controllers.zju_global import BENCH_LIMITS, GlobalPlan
        self.assertEqual(BENCH_LIMITS,(50,50))
        for phase in range(self.plan.length):
            self.assertFalse(self.plan.limit_reason(phase,BENCH_LIMITS))
        for moving,on,blocked in ((50,50,False),(51,50,True),(50,51,True)):
            counts=SimpleNamespace(moved_at=lambda _:range(moving),electrical_stages=lambda _:((None,0,range(on)),))
            self.assertEqual(bool(GlobalPlan.limit_reason(counts,0,BENCH_LIMITS)),blocked)

    def test_exact_visible_sites_including_outlets(self):
        for k in range(self.plan.length):
            sites=set(self.plan.positions_at(k).values())-POOLS
            self.assertEqual(match_phase(self.plan,sites),k)
        sites=set(self.plan.positions_at(7).values())-POOLS
        for wrong in (sites-{411},sites|{405}):
            with self.assertRaises(ValueError):match_phase(self.plan,wrong)

    def test_resume_rebases_only_on_final_ack(self):
        s=ZjuSequence(self.plan,.1);s.suspended=True;s.index=4
        base=self.plan.active_at(7)
        first=s.request_restore(7,base|{18},4)
        self.assertNotIn(412,first.active)
        self.assertEqual(first.active,base)
        self.assertEqual(s.index,4)
        s.applied(first,8)
        self.assertEqual(s.index,8)
        self.assertIsNone(s.next_request(9))
        self.assertEqual(s.next_request(10,True).phase,8)

    def test_restore_cannot_skip_triple_stretch_and_rearm(self):
        s=ZjuSequence(self.plan,.1);s.suspended=True;s.index=2
        with self.assertRaisesRegex(ValueError,'收尾'):
            s.request_restore(2,self.plan.active_at(1),10)
        self.assertIsNone(s.pending)

    def test_blue_sample_pose_and_partial_outlet(self):
        import numpy as np
        from types import SimpleNamespace
        from unittest.mock import patch
        from controllers.zju_live_phase import observed_sites
        from dmf.layout import cell_from_electrode_id as cell
        image=np.full((624,624,3),(33,64,114),np.uint8)
        field=SimpleNamespace(corners=((72,72),(552,72),(552,552),(72,552)))
        def mark(i,width=20):
            row,col=cell(i);y,x=(row+3)*24,(col+3)*24
            image[y+2:y+22,x+2:x+2+width]=(39,24,0)
        with patch('controllers.zju_live_phase.locate_field',return_value=field):
            with self.assertRaises(ValueError):observed_sites(image)
            for eid in (412,7,14,121,261,280,387):mark(eid)
            self.assertEqual(match_phase(self.plan,observed_sites(image)),1)
            mark(411,6)
            with self.assertRaisesRegex(ValueError,'411'):observed_sites(image)
