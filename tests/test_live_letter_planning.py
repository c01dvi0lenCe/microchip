import unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch
import numpy as np

from dmf.vision.live_array_sites import measure, Window, UNKNOWN, PRESENT, CLEAR
from dmf.layout import cell_from_electrode_id


class LiveSitesTests(unittest.TestCase):
    def setUp(self):
        self.im=np.zeros((624,624,3),np.uint8)
        self.im[:]=(35,67,102)

    def paint(self,i,color):
        r,c=cell_from_electrode_id(i)
        y,x=(r+3)*24,(c+3)*24
        self.im[y+1:y+23,x+1:x+23]=color

    def test_pool_and_drop_are_independent(self):
        self.paint(402,(43,4,3));self.paint(91,(40,5,3))
        pools,sites=measure(self.im,[91,92,401])
        self.assertEqual(pools[402],PRESENT)
        self.assertEqual(pools[404],CLEAR)
        self.assertEqual(sites,{91:PRESENT,92:CLEAR,401:CLEAR})

    def test_shadow_and_connected_foreground_never_confirm(self):
        self.im[:]=0
        self.assertEqual(set(measure(self.im,[51])[0].values()),{UNKNOWN})
        self.im[7*24:8*24,12*24:14*24]=(40,5,3)
        self.assertNotEqual(measure(self.im,[90,91])[1][91],PRESENT)

    def test_dark_green_pool_and_target_without_relaxing_identity_of_empty_sites(self):
        self.paint(402,(0,7,0));self.paint(115,(4,12,3))
        self.paint(412,(0,0,0));self.paint(260,(70,115,74))
        pools,sites=measure(self.im,[115,116,260])
        self.assertEqual((pools[402],pools[406],pools[412]),(PRESENT,CLEAR,UNKNOWN))
        self.assertEqual(sites,{115:PRESENT,116:CLEAR,260:UNKNOWN})

    def test_green_cast_blackout_or_scattered_pixels_never_confirm(self):
        self.im[:]=(0,7,0)
        self.assertEqual(set(measure(self.im,[91])[0].values()),{UNKNOWN})
        self.im[:]=(35,67,102);self.paint(402,(0,0,0))
        self.im[::5,::5]=(0,8,0)
        self.assertEqual(measure(self.im,[])[0][402],UNKNOWN)

    def test_evidence_needs_distinct_consecutive_fresh_frames(self):
        w=Window()
        for k in range(5):
            t=k*125_000_000
            w.add('step23',1,k,t,t+20_000_000,{91:PRESENT,92:CLEAR})
        self.assertEqual(w.stable(),{91:PRESENT,92:CLEAR})
        self.assertFalse(w.valid(t+250_000_001))
        w.add('step23',1,6,t+250_000_000,t+250_000_000,{91:PRESENT})
        self.assertFalse(w.stable())
        w.add('step24',1,7,t+375_000_000,t+375_000_000,{91:PRESENT})
        self.assertEqual(len(w.rows),1)
        w.add('step24',1,7,t+375_000_000,t+375_000_000,{91:PRESENT})
        self.assertEqual(len(w.rows),1)
        w.add('step24',1,8,t+500_000_000,t+800_000_000,{91:PRESENT})
        self.assertFalse(w.rows)

    def test_loss_of_one_target_revokes_in_same_frame(self):
        w=Window()
        for k in range(5):w.add(1,2,k,k*125000000,k*125000000,{14:PRESENT,34:PRESENT})
        self.assertEqual(len(w.stable()),2)
        w.add(1,2,5,625000000,625000000,{14:UNKNOWN,34:PRESENT})
        self.assertEqual(w.stable(),{34:PRESENT})


class GuiObserverTests(unittest.TestCase):
    def test_post_ack_frames_only_no_camera_or_command_side_effects(self):
        from controllers.live_letter_preview import LiveObserver
        from controllers.zju_global import ZjuSequence,load_plan
        plan=load_plan();seq=ZjuSequence(plan,1);seq.index=24
        anchor=1_000_000_000; status=Mock()
        a=SimpleNamespace(_timed_mix=seq,_open_loop_plan=plan,_timed_mix_owned=True,
            _timed_mix_kind='open_loop',_timed_mix_worker=None,_open_loop_journal=Mock(),
            is_simulation_mode=lambda:False,is_connected=True,hardware_state_uncertain=False,
            _timed_mix_disconnect_requested=False,_timed_mix_release_requested=False,
            _open_loop_state_rejection=lambda _:None,_zju_applied_ns=anchor,
            camera_running=True,root=Mock(),open_loop_live_status_var=status)
        w=LiveObserver(a)
        def send(n,stamp):
            a._latest_camera_packet=SimpleNamespace(video_id='bench',image_bgr=None,
                timing=SimpleNamespace(capture_epoch=1,capture_frame_id=n,receive_perf_counter_ns=stamp))
            with patch('time.perf_counter_ns',return_value=stamp+1):
                w.tick();w.tick()
        with patch.object(w.pool,'submit',side_effect=lambda fn,*args:fn(*args)),patch('controllers.live_letter_preview.rectify'),patch(
                'controllers.live_letter_preview.measure',side_effect=lambda _,ids:({},{i:PRESENT for i in ids})):
            send(0,anchor-100)
            self.assertFalse(w.pose.rows)
            for i in range(1,6):send(i,anchor+i*125000000)
            self.assertIn('全部目标位置连续可见',status.set.call_args.args[0])
            seq.pending=object()
            send(6,anchor+750000000)
            self.assertFalse(w.pose.rows)
            self.assertNotIn('全部目标',status.set.call_args.args[0])
            seq.pending=None;seq.index=25;a._zju_applied_ns=anchor+810000000
            send(7,anchor+875000000)
            self.assertFalse(w.pose.stable())
            a.camera_running=False;w.tick()
            self.assertNotIn('全部目标',status.set.call_args.args[0])
        self.assertEqual(a._open_loop_journal.visual_positions.call_count,6)

    def test_cse_requires_visible_usable_sources(self):
        from controllers.cse_simulation import build_cse
        for sources in ([],[406,410]):
            with self.assertRaises(ValueError):build_cse(sources)

    def test_six_visible_sources_form_complete_cse(self):
        import json
        from pathlib import Path
        from controllers.cse_simulation import build_cse
        from controllers.zju_global import POOLS,THROATS
        from dmf.layout import electrode_id
        p=build_cse(POOLS)
        goals=json.loads((Path(__file__).resolve().parents[1]/'presets/CSE写字母.json').read_text(
            encoding='utf8'))['settings']['target_shape_cells']
        self.assertEqual(set(p.positions_at(p.length-1).values()),{electrode_id(r-2,c) for r,c in goals})
        self.assertEqual(len(p.routes),31)
        self.assertEqual(p.hold_ids,set(THROATS.values()))
