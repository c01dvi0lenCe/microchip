import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch

from controllers.bench_layout_plan import build_layout, decode_pattern, encode_pattern


class LayoutTests(unittest.TestCase):
    def test_core_sources_at_zero_and_multiple_destinations(self):
        plan = build_layout([43, 203], [], [47, 207], [45], [])
        self.assertEqual(set(plan.positions_at(0).values()), {43, 203})
        self.assertEqual(set(plan.positions_at(plan.length-1).values()), {47,207})
        self.assertNotIn(45, {i for route in plan.routes.values() for i in route})
        with self.assertRaises(ValueError): plan.bind_initial({198})

    def test_unused_droplets_are_preserved(self):
        plan = build_layout([43, 203], [], [47], [], [])
        self.assertIn(203, plan.active_at(plan.length-1))

    def test_core_and_dispense_in_same_plan(self):
        plan = build_layout([303], [402], [27, 307], [], [])
        self.assertIn(303, plan.active_at(0))
        self.assertEqual(len(plan.pulls), 1)
        self.assertTrue(all(401 in plan.active_at(i) for i in range(plan.length)))

    def test_unknown_fault_and_obstacle_cannot_be_goals(self):
        for goals, blocks, unknown in [([91],[],[]),([45],[45],[]),([45],[],[46])]:
            with self.assertRaises(ValueError):build_layout([43], [], goals, blocks, unknown)

    def test_pattern_round_trip_has_no_runtime_state(self):
        data=encode_pattern([43,207],[103])
        self.assertEqual(decode_pattern(data), ({43,207},{103}))
        for bad in ({'routes':{}},{'settings':{'target_shape_cells':[[20,0]]}},
                    {'settings':{'target_shape_cells':[[True,0]]}}):
            with self.assertRaises(ValueError):decode_pattern(bad)


class EvidenceTests(unittest.TestCase):
    def test_appearance_alone_never_becomes_model_evidence(self):
        import numpy as np
        from dmf.vision.bench_g4_sites import mask_sites
        from dmf.vision.live_array_sites import UNKNOWN,PRESENT,CLEAR
        m=np.zeros((624,624),np.uint8)
        _,s=mask_sites(m,{1:PRESENT,2:CLEAR})
        self.assertEqual((s[1],s[2],s[3]),(UNKNOWN,CLEAR,UNKNOWN))
        m[76:92,76:92]=255
        self.assertEqual(mask_sites(m,{1:PRESENT})[1][1],PRESENT)
        self.assertEqual(mask_sites(m,{1:CLEAR})[1][1],UNKNOWN)

    def test_native_tile_border_does_not_certify_and_deadline_skips_work(self):
        import numpy as np
        from dmf.vision.bench_g4_sites import native_review
        from dmf.vision.live_array_sites import PRESENT,UNKNOWN
        for border,deadline,expected in ((True,None,UNKNOWN),(False,None,PRESENT),(False,0,UNKNOWN)):
            raw=np.zeros((624,624,3),np.uint8);mask=np.zeros((624,624),np.uint8)
            local=np.zeros((512,512),np.uint8);local[75:93,75:93]=255
            if border:local[:80,80]=255
            predictor=Mock();predictor.predict_batch.return_value=[local]
            _,s=native_review(mask,({},{1:PRESENT}),raw,np.eye(3),predictor,deadline)
            self.assertEqual(s[1],expected)
            self.assertEqual(predictor.predict_batch.call_count,0 if deadline==0 else 1)

    def test_shadow_requires_new_whole_step_and_never_calls_output(self):
        from controllers.bench_layout_desk import LayoutDesk
        from dmf.vision.live_array_sites import PRESENT
        desk=object.__new__(LayoutDesk);desk.a=Mock();desk.a._timed_mix_owned=False
        desk.info=Mock();desk.reference=None;desk.blocks=set();desk.goals={1}
        desk.shadow_active=True;desk.shadow_paused=False;desk.shadow_since=20;desk.shadow_index=0
        desk.job=desk.timer=None
        desk.plan=NS(length=1,routes={'D':[1]},positions_at=lambda _: {'D':1})
        s=(('camera',0),frozenset({1}),frozenset(),frozenset(),0)
        desk.signature=desk.frozen=s;desk.snapshot=lambda:s
        desk.window=NS(rows=[(None,None,None,20)],stable=lambda:{1:PRESENT})
        desk.a._letter_observer.body_review.states.return_value={'D':{'b':1,'step_ready':True}}
        with patch('controllers.bench_layout_desk.time.perf_counter_ns',return_value=200):
            desk.refresh();self.assertTrue(desk.shadow_active)
            desk.window.rows[0]=(None,None,None,100);desk.refresh();self.assertFalse(desk.shadow_active)
        desk.a.start_open_loop.assert_not_called();desk.a.manual_toggle_electrode.assert_not_called()

    def test_shadow_ready_retracted_between_refresh_and_click_cannot_advance(self):
        from controllers.bench_layout_desk import LayoutDesk,SHADOW
        d=object.__new__(LayoutDesk);d.a=Mock();d.a._timed_mix_owned=False
        d.sync_actions=Mock();d.info=Mock();d.reference=None;d.blocks=set();d.goals={47,207}
        d.mode=Mock();d.mode.get.return_value=SHADOW
        d.shadow_active=True;d.shadow_paused=False;d.shadow_since=20;d.shadow_index=0
        d.shadow_ready=False;d.job=d.timer=None
        d.plan=NS(length=2,routes={'A':[43,44],'B':[203,204]},
                  positions_at=lambda _: {'A':43,'B':203})
        s=(('cam',1),{43,203},set(),set(),0)
        d.signature=d.frozen=s;d.snapshot=lambda:s;d.window=NS(rows=[(None,None,None,100)])
        signals={'A':{'b':43,'step_ready':True},'B':{'b':203,'step_ready':False}}
        d.a._letter_observer.body_review.states.return_value=signals
        with patch('controllers.bench_layout_desk.time.perf_counter_ns',return_value=200):
            d.refresh();self.assertFalse(d.shadow_ready)
            signals['B']['step_ready']=True;d.refresh()
            self.assertTrue(d.shadow_ready);self.assertEqual(d.shadow_index,0)
            signals['A']['step_ready']=False;self.assertFalse(d.start())
            self.assertFalse(d.shadow_ready);self.assertEqual(d.shadow_index,0)
            signals['A']['step_ready']=True;d.refresh()
            self.assertTrue(d.start());self.assertEqual(d.shadow_index,1)
            self.assertFalse(d.shadow_ready)
        d.a.start_open_loop.assert_not_called();d.a.step_open_loop.assert_not_called()
        d.a.manual_toggle_electrode.assert_not_called()

    def test_pause_rejects_timed_manual_rearm(self):
        from controllers.bench_layout_desk import LayoutDesk,CLOCK
        from controllers.bench_layout_plan import KIND
        desk=object.__new__(LayoutDesk);a=desk.a=Mock();desk.mode=Mock();desk.mode.get.return_value=CLOCK
        a._timed_mix_owned=True;a._timed_mix_kind='open_loop';a._open_loop_running_kind=KIND
        a.is_connected=True;a.hardware_state_uncertain=a._timed_mix_disconnect_requested=a._timed_mix_release_requested=False
        a._timed_mix=NS(running=True,suspended=True,clock_enabled=False)
        with patch('controllers.bench_layout_desk.messagebox.askyesno') as confirm:
            desk.start();confirm.assert_not_called()
        self.assertFalse(a._timed_mix.clock_enabled)
