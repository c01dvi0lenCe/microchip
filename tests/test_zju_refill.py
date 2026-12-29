import tempfile
import unittest
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from controllers.zju_global import load_plan
from controllers.zju_refill import Refill
from controllers.zju_global import KIND
from main import STM32MatrixController


class RefillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = load_plan()

    def test_manual_whole_array_preserves_fault_hold_and_rearm(self):
        r=Refill(self.plan,0)
        self.assertTrue(r.reason({405:1},100,1))
        self.assertTrue(r.reason({406:1},100,1))
        self.assertFalse(r.reason({406:0},100,1))
        self.assertFalse(r.reason({99:1},100,1))
        from controllers.zju_refill import LANES
        for p,t,f,s in LANES.values():
            self.assertIn(t,r.active);self.assertNotIn(p,r.active)
            self.assertTrue(r.reason({s:1},100,1))
            self.assertFalse(r.reason({f:1},100,2));r.applied({f:1},3)
            self.assertTrue({t,f}<=r.active);self.assertNotIn(p,r.active)
            for action in ({t:0},{f:0},{p:1}):
                self.assertTrue(r.reason(action,100,3.999))
            self.assertTrue(r.reason({s:1},100,3.999))
            self.assertFalse(r.reason({s:1},100,4));r.applied({s:1},4)
            finish={f:0}
            self.assertTrue(r.reason({p:1},100,5))
            self.assertTrue(r.reason({t:0},100,5))
            self.assertTrue(r.reason(finish,100,4.999))
            self.assertFalse(r.reason(finish,100,5));r.applied(finish,5)
            self.assertTrue({t,s}<=r.active);self.assertFalse({p,f}&r.active)
            r.applied({s:0},6)
            self.assertFalse(r.difference())

    def test_planned_core_is_available_to_operator(self):
        r=Refill(self.plan,7)
        # Core electrodes remain under manual control while paused.
        self.assertFalse(r.reason({7:1},100,2))
        self.assertTrue(r.reason({411:0},100,2))


class GuiRefillTests(unittest.TestCase):
    def setUp(self):
        root=tk.Tk();root.withdraw()
        self.a=a=STM32MatrixController(root,operator_only=True)
        self.tmp=tempfile.TemporaryDirectory()
        a.open_loop_output_root=Path(self.tmp.name)
        a.open_loop_kind_var.set(KIND);a.on_open_loop_kind_changed()
        a.ser=SimpleNamespace(is_open=True,in_waiting=0,close=lambda:None);a.is_connected=True
        self.stream=a.electrode_event_stream
        self.sent=[]
        def apply(changes):
            self.sent.append(dict(changes))
            with self.stream.lock:
                self.stream.active.update(i for i,v in changes.items() if v)
                self.stream.active.difference_update(i for i,v in changes.items() if not v)
            return SimpleNamespace(applied=True,sequence=len(self.sent),error='')
        self.enterContext(patch.object(a.electrode_transactions,'apply_changes',side_effect=apply))
        self.enterContext(patch.object(a.electrode_transactions,'all_off',return_value=True))
        self.stream.emit(dict(event='all_off_confirmed'))

    def tearDown(self):
        self.a.stop_timed_mixing()
        if self.a._timed_mix_worker is not None:self.ack()
        self.a.is_connected=False;self.a.ser=None;self.a.on_close();self.tmp.cleanup()

    def ack(self):
        self.a._timed_mix_worker.join(2);self.a._timed_mix_tick()

    def test_manual_dispense_uses_joint_outlet_pool_commit(self):
        import time
        a=self.a
        self.assertTrue(a.start_open_loop());self.ack();a.pause_resume_open_loop()
        with patch('time.monotonic',return_value=time.monotonic()) as clock:
            self.assertTrue(a._queue_open_loop_manual({387:1}));self.ack()
            start=clock.return_value
            clock.return_value=start+.999
            self.assertFalse(a._queue_open_loop_manual({412:1}))
            self.assertFalse(a._queue_open_loop_manual({411:0}))
            self.assertTrue({411,387}<=a._active_electrode_ids())
            clock.return_value=start+1
            self.assertTrue(a._queue_open_loop_manual({367:1}));self.ack()
            self.assertFalse(a._queue_open_loop_manual({412:1}))
            clock.return_value+=1
            self.assertTrue(a._queue_open_loop_manual({387:0}));self.ack()
        self.assertEqual(self.sent[1:],[{387:1},{367:1},{387:0}])
        self.assertEqual(a._active_electrode_ids(),a._open_loop_plan.active_at(0)|{367})
        self.assertTrue(a._timed_mix.suspended)
        self.assertEqual(a._timed_mix.index,1)

    def test_live_pose_different_from_pause_and_next_is_single(self):
        from collections import deque
        from dmf.vision.contracts import FramePacket, FrameTiming
        import numpy as np
        import time
        a=self.a
        self.assertTrue(a.start_open_loop());self.ack()
        self.assertEqual(a._zju_limits,(50,50))
        a.pause_resume_open_loop()
        self.assertTrue(a._queue_open_loop_manual({18:1}));self.ack()
        self.assertFalse(a._queue_open_loop_manual({405:1}))
        self.assertFalse(a._queue_open_loop_manual({406:1}))
        now=[a._zju_applied_ns+125_000_000]
        callbacks=deque()
        a.camera_running=True
        image=np.zeros((32,32,3),np.uint8)
        def frame(i):
            a._latest_camera_packet=FramePacket('camera',i,i/8,'host_receive_monotonic',image,
                FrameTiming(capture_frame_id=i,receive_perf_counter_ns=now[0],capture_epoch=12))
        with patch('time.perf_counter_ns',side_effect=lambda:now[0]),patch.object(
                a.root,'after',side_effect=lambda delay,fn:callbacks.append(fn)),patch(
                'controllers.zju_live_phase.observed_sites',return_value={7,14,121,261,280,387}),patch(
                'tkinter.messagebox.askyesno',return_value=True):
            frame(1);a.pause_resume_open_loop()
            for i in range(2,11):
                now[0]+=125_000_000;frame(i);callbacks.popleft()()
        self.assertEqual(a._timed_mix.index,1)
        self.ack()
        self.assertFalse(a._timed_mix.suspended)
        self.assertEqual(a._timed_mix.index,2)
        self.assertEqual(a._active_electrode_ids(),a._open_loop_plan.active_at(1))
        self.assertEqual(len(self.sent),3)
        a._timed_mix.deadline=time.monotonic()-.1
        self.assertTrue(a.step_open_loop());self.ack()
        self.assertIsNotNone(a._timed_mix.transfer_ack_at)
        self.assertEqual(a._timed_mix.index,2)
        a.camera_running=False

    def test_no_camera_and_no_match_leave_manual_available(self):
        a=self.a
        self.assertTrue(a.start_open_loop());self.ack();a.pause_resume_open_loop()
        a.pause_resume_open_loop()
        self.assertTrue(a._timed_mix.suspended)
        self.assertEqual(len(self.sent),1)
        self.assertTrue(a._queue_open_loop_manual({53:1}));self.ack()
        a._zju_limits=(20,30)  # Inject a lower cap to exercise rejection on this 30-drop plan.
        with self.assertRaises(ValueError):a._zju_restore_matched(26)
        self.assertEqual(a._timed_mix.index,1)

    def test_manual_confirmation_restores_and_consumes_only_one_step(self):
        a=self.a
        self.assertTrue(a.start_open_loop());self.ack()
        a.pause_resume_open_loop()
        a.pause_resume_open_loop()  # no camera; cannot claim visual confirmation
        self.assertTrue(a._queue_open_loop_manual({53:1}));self.ack()
        with patch('tkinter.simpledialog.askinteger',return_value=1),patch('tkinter.messagebox.askyesno',return_value=True):
            a.zju_manual_confirm()
            a.zju_manual_confirm()
        self.assertEqual(a._timed_mix.index,1)
        self.ack()
        self.assertEqual(a._timed_mix.index,2)
        self.assertFalse(a.step_open_loop())
        a._timed_mix.deadline=0;a._timed_mix_tick();self.ack()
        ack=a._timed_mix.transfer_ack_at
        self.assertIsNotNone(ack)
        with patch('time.monotonic',return_value=ack+1.01):
            a._timed_mix_tick();self.ack()
            self.assertEqual(a._timed_mix.index,3)
            self.assertEqual(a._active_electrode_ids(),a._open_loop_plan.active_at(2))
            a._timed_mix.deadline=0;a._timed_mix_tick()
        self.assertEqual(len(self.sent),5)
        a.stop_timed_mixing()
        steps=(a._open_loop_output_dir/'steps.csv').read_text(encoding='utf-8-sig')
        self.assertIn('operator_confirmed_pose_and_one_step',steps)
        self.assertIn('operator_one_step',steps)
        self.assertNotIn('pose_matched_known_hold',steps)

    def test_cancel_or_over_limit_does_not_restore_or_send_next(self):
        a=self.a
        self.assertTrue(a.start_open_loop());self.ack();a.pause_resume_open_loop()
        a._zju_limits=(20,30)
        for phase,answer in ((3,False),(25,True)):
            with patch('tkinter.simpledialog.askinteger',return_value=phase),patch('tkinter.messagebox.askyesno',return_value=answer):
                a.zju_manual_confirm()
            self.assertTrue(a._timed_mix.suspended)
            self.assertIsNone(a._timed_mix.operator_next)
            self.assertEqual(len(self.sent),1)
