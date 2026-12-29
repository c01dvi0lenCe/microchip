import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch

from controllers.core_position_preview import CORE_IDS,preview_path
from controllers.live_letter_preview import LiveObserver
from dmf.vision.live_array_sites import CLEAR,PRESENT,SPANNING,UNKNOWN


class CorePositionTests(unittest.TestCase):
    def test_route_only_from_stable_positions_and_clear_goal(self):
        s=dict.fromkeys(CORE_IDS,CLEAR);s[201]=PRESENT
        self.assertEqual(preview_path(s,201,203),[201,202,203])
        for state in (CLEAR,SPANNING,UNKNOWN):
            with self.assertRaises(ValueError):preview_path(s|{201:state},201,203)
        for state in (PRESENT,SPANNING,UNKNOWN):
            with self.assertRaises(ValueError):preview_path(s|{203:state},201,203)
        with self.assertRaises(ValueError):preview_path({201:PRESENT,203:CLEAR},201,203)

    def test_observed_neighbors_faults_and_edges_stay_blocked(self):
        s=dict.fromkeys(CORE_IDS,CLEAR);s[201]=PRESENT
        for bad in (UNKNOWN,SPANNING,PRESENT):
            with self.assertRaises(ValueError):preview_path(s|{222:bad},201,203)
        with self.assertRaises(ValueError):preview_path(s,201,91)
        with self.assertRaises(ValueError):preview_path(s,201,405)

    def test_gui_one_pass_separate_task_log_and_invalidation(self):
        root=tk.Tk();root.withdraw()
        a=SimpleNamespace(root=root,open_loop_live_status_var=tk.StringVar(root),camera_running=True,
            is_simulation_mode=lambda:False,_open_loop_journal=Mock(),_latest_camera_packet=None)
        w=LiveObserver(a);base=time.perf_counter_ns()+10000
        context=('step',2,1,'实物')
        w.hardware_step=lambda:(None,2,1)
        w.context=lambda _: (context,(203,401),1)
        w.open_core();panel=w.core_panel;panel.win.withdraw()
        base=max(base,panel.opened+1)
        s=dict.fromkeys(CORE_IDS,CLEAR);s[201]=PRESENT
        def send(i,epoch=2):
            ns=base+i*125_000_000
            a._latest_camera_packet=SimpleNamespace(video_id='offline',image_bgr=None,
                timing=SimpleNamespace(receive_perf_counter_ns=ns,capture_epoch=epoch,capture_frame_id=i))
            with patch('time.perf_counter_ns',return_value=ns+1):
                w.tick();w.tick()
            return ns
        try:
            with patch.object(root,'after',return_value=None),patch.object(w.pool,'submit',side_effect=lambda fn,*args:fn(*args)),patch(
                    'controllers.live_letter_preview.rectify'),patch('controllers.live_letter_preview.measure',
                    side_effect=lambda _,ids:({}, {k:s.get(k,UNKNOWN) for k in ids})) as measure:
                for i in range(5):ns=send(i)
                self.assertEqual(measure.call_count,5)
                logged=a._open_loop_journal.visual_positions.call_args.args[-2]
                self.assertEqual(set(logged),{203,401})
                self.assertEqual(panel.evidence.stable(),s)
                panel.source.set('201');panel.goal.set('203')
                with patch('time.perf_counter_ns',return_value=ns+2):panel.plan()
                self.assertIn('201 → 202 → 203',panel.result.get())
                self.assertIsNone(w.bench_candidate)
                with patch('time.perf_counter_ns',return_value=ns+250_000_001):w.tick();panel.plan()
                self.assertIsNone(panel.route_state)
                self.assertNotIn('→',panel.result.get())
                send(6,epoch=3)
                self.assertFalse(panel.evidence.stable())
                w.close_core();send(7,epoch=3)
                self.assertEqual(set(measure.call_args.args[1]),{203,401})
        finally:w.shutdown();root.destroy()
