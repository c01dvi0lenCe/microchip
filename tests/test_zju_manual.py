from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from main import STM32MatrixController
from controllers.zju_global import KIND, POOLS, THROATS, FIRST, SECOND, load_plan
from dmf.vision.reservoir_watch import outlet_cells


class PlanTests(unittest.TestCase):
    def test_expected_positions_and_source_holds(self):
        p=load_plan()
        self.assertEqual(p.length,39)
        self.assertEqual(p.active_at(0),{401,403,407,411,413,415})
        self.assertEqual(set(p.moved_at(1).values()),{7,14,121,261,280,387})
        self.assertEqual(p.active_at(1),p.active_at(0)|set(FIRST.values()))
        self.assertEqual(set(p.moved_at(2).values()),{27,34,122,262,279,367})
        self.assertEqual(p.active_at(2),set(THROATS.values())|set(SECOND.values()))
        self.assertEqual(len(p.positions_at(38)),30)
        self.assertEqual(len(p.active_at(38)),36)
        self.assertEqual(max(len(p.moved_at(i)) for i in range(p.length)),16)
        with self.assertRaises(ValueError):load_plan({121})
        self.assertNotIn(414,load_plan({414}).active_at(0))

    def test_all_30_dispensings_include_off_throat_on_then_pool_rearm(self):
        p=load_plan(POOLS)
        transfers=0
        for d,(src,k,j,n) in p.pulls.items():
            throat,first,_=outlet_cells(src)
            self.assertEqual(next(i for i in p.routes[d] if i is not None),throat)
            for t in range(k,n):
                self.assertNotIn(src,p.active_at(t))
                self.assertIn(throat,p.active_at(t))
                if t>=j:self.assertIn(first,p.active_at(t))
            (_,_,stretch),(_,_,end)=p.electrical_stages(n)
            self.assertTrue({throat,first,SECOND[src]} <= stretch)
            self.assertNotIn(src,stretch)
            self.assertTrue({throat,SECOND[src]} <= end)
            self.assertFalse({src,first} & end)
            transfers+=1
        self.assertEqual(transfers,30)

    def test_all_targets_translated_intact_and_schedule_reproducible(self):
        import json
        from controllers.zju_global import PRESETS
        from scripts.plan_zju_global_review import build
        preset=PRESETS/'ZJU写字母.json'
        original=json.loads(preset.read_text(encoding='utf8'))['settings']['target_shape_cells']
        plan=load_plan()
        self.assertEqual(set(plan.positions_at(plan.length-1).values()),{20*(r-2)+c for r,c in original})
        _,steps=build(preset,POOLS,bench=True)
        self.assertEqual(len(steps),plan.length)
        for k,s in enumerate(steps):
            self.assertEqual(plan.positions_at(k),{f'D{d}':pos for d,pos in s['expected'].items()})

    def test_no_fault_or_guard_ever_energized(self):
        p=load_plan(POOLS)
        self.assertEqual(POOLS,{402,404,408,412,414,416})
        with self.assertRaisesRegex(ValueError,'406'):load_plan({406})
        forbidden={71,90,91,92,111,317,336,337,338,357,373,392,393,394,399,400,405}
        self.assertFalse({i for path in p.routes.values() for i in path} & (forbidden|{406}))
        for k in range(p.length):
            for _,_,active in p.electrical_stages(k):
                self.assertFalse(active & (forbidden|{406}|POOLS))
                self.assertTrue(set(THROATS.values())<=active)


class GuiTests(unittest.TestCase):
    def setUp(self):
        self.root=tk.Tk();self.root.withdraw()
        self.a=STM32MatrixController(self.root);a=self.a
        self.tmp=tempfile.TemporaryDirectory();a.open_loop_output_root=Path(self.tmp.name)
        a.open_loop_kind_var.set(KIND);a.on_open_loop_kind_changed()
        a.open_loop_dwell_var.set(.1)

    def tearDown(self):
        self.a.stop_timed_mixing()
        self.a.is_connected=False;self.a.ser=None;self.a.on_close();self.tmp.cleanup()

    def test_no_auto_or_queued_click(self):
        a=self.a
        patched=patch('time.monotonic',return_value=time.monotonic())
        clock=patched.start()
        self.addCleanup(patched.stop)
        self.assertIsNotNone(a.precheck_open_loop())
        self.assertFalse(a._active_electrode_ids())
        self.assertTrue(a.start_open_loop(manual=False))
        self.assertTrue(a._timed_mix.manual)
        a._timed_mix.deadline=time.monotonic()+1
        self.assertFalse(a.step_open_loop())
        self.assertFalse(a._timed_mix_step_requested)
        for k in range(1,a._open_loop_plan.length):
            a._timed_mix.deadline=time.monotonic()-.01
            a._timed_mix_tick()
            self.assertEqual(a._timed_mix.index,k)
            self.assertTrue(a.step_open_loop())
            if a._timed_mix.transfer_ack_at is not None:
                self.assertFalse(a.step_open_loop())
                self.assertEqual(a._active_electrode_ids(),a._open_loop_plan.electrical_stages(k)[0][2])
                clock.return_value+=1
                a._timed_mix_tick()
            self.assertEqual(a._active_electrode_ids(),a._open_loop_plan.active_at(k))
        a._timed_mix.deadline=time.monotonic()-.01
        a._timed_mix_tick()
        self.assertFalse(a._timed_mix_owned)
        self.assertFalse(a.step_open_loop())  # cannot restart accidentally

    def test_real_transport_fake_joint_ack_and_limit(self):
        a=self.a;a.mode_var.set('实物');a.is_connected=True
        a.ser=SimpleNamespace(write=lambda _:None,close=lambda:None,is_open=True,in_waiting=0)
        a.electrode_event_stream.emit(dict(event='all_off_confirmed'))
        def ack(changes):
            return SimpleNamespace(applied=True,sequence=10,error='')
        with patch.object(a,'_zju_authorize',return_value=(6,12)),patch.object(
                a.electrode_transactions,'apply_changes',side_effect=ack) as send:
            self.assertTrue(a.start_open_loop())
            self.assertFalse(a.step_open_loop())
            a._timed_mix_worker.join(2);a._timed_mix_tick()
            self.assertEqual(a._timed_mix.index,1)
            a.electrode_event_stream.active=set(a._active_electrode_ids())
            a._timed_mix.deadline=time.monotonic()-.01
            self.assertTrue(a.step_open_loop())
            a._timed_mix_worker.join(2);a._timed_mix_tick()
            a.electrode_event_stream.active=set(a._active_electrode_ids())
            a._timed_mix.deadline=time.monotonic()-.01
            self.assertFalse(a.step_open_loop())
            self.assertEqual(send.call_count,2)
            self.assertEqual(send.call_args.args[0],dict.fromkeys(FIRST.values(),1))

    def test_operator_joint_rearm_and_failure_keeps_next_phase_unsent(self):
        a=self.a;a._operator_only=True;a.mode_var.set('实物');a.is_connected=True
        a.ser=SimpleNamespace(write=lambda _:None,close=lambda:None,is_open=True,in_waiting=0)
        a.electrode_event_stream.emit(dict(event='all_off_confirmed'))
        applied=SimpleNamespace(applied=True,sequence=23,error='')
        failed=SimpleNamespace(applied=False,sequence=24,error='timeout')
        with patch.object(a,'_zju_authorize',return_value=(6,18)),patch.object(
                a.electrode_transactions,'apply_changes',side_effect=[applied,applied,failed]) as send:
            self.assertTrue(a.start_open_loop())
            for k in (1,2):
                a._timed_mix_worker.join(2);a._timed_mix_tick()
                self.assertFalse(a._queue_open_loop_manual({90:1}))
                a.electrode_event_stream.active=set(a._active_electrode_ids())
                a._timed_mix.deadline=time.monotonic()-.01
                self.assertTrue(a.step_open_loop())
            self.assertEqual(send.call_args_list[0].args[0],dict.fromkeys(THROATS.values(),1))
            a._timed_mix_worker.join(2);a._timed_mix_tick()
            self.assertEqual(send.call_args.args[0],dict.fromkeys(SECOND.values(),1))
            self.assertTrue(a.hardware_state_uncertain)
            self.assertEqual(a._timed_mix.index,2)
            self.assertFalse(a.step_open_loop())
            self.assertEqual(send.call_count,3)

    def test_fake_device_releases_only_six_first_cells_after_one_second(self):
        a=self.a;a._operator_only=True;a.mode_var.set('实物');a.is_connected=True
        a.ser=SimpleNamespace(write=lambda _:None,close=lambda:None,is_open=True,in_waiting=0)
        stream=a.electrode_event_stream;stream.emit(dict(event='all_off_confirmed'))
        calls=[]
        def apply(changes):
            calls.append((time.monotonic(),dict(changes)))
            with stream.lock:
                stream.active.difference_update(i for i,x in changes.items() if not x)
                stream.active.update(i for i,x in changes.items() if x)
            return SimpleNamespace(applied=True,sequence=len(calls),error='')
        with patch.object(a,'_zju_authorize',return_value=(6,18)),patch.object(
                a.electrode_transactions,'apply_changes',side_effect=apply):
            self.assertTrue(a.start_open_loop())
            for _ in range(2):
                a._timed_mix_worker.join(2);a._timed_mix_tick()
                a._timed_mix.deadline=0
                self.assertTrue(a.step_open_loop())
            a._timed_mix_worker.join(2);a._timed_mix_tick()
            ack=a._timed_mix.transfer_ack_at
            self.assertIsNotNone(ack)
            self.assertFalse(a.step_open_loop())
            self.assertEqual(calls[2][1],dict.fromkeys(SECOND.values(),1))
            while a._timed_mix.index==2 and time.monotonic()<ack+4:
                a._timed_mix_tick()
                time.sleep(.01)
            self.assertEqual(len(calls),4)
            self.assertGreaterEqual(calls[3][0]-ack,1.)
            self.assertEqual(calls[3][1],dict.fromkeys(FIRST.values(),0))
            self.assertEqual(a._timed_mix.index,3)
            a._timed_mix_tick()
            self.assertEqual(len(calls),4)
