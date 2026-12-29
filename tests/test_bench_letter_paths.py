import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
import json
import tempfile
import time
import tkinter as tk

from controllers.zju_global import POOLS,ZjuSequence,load_plan
from controllers.cse_simulation import build_letter


class BenchLetterPaths(unittest.TestCase):
    def test_five_pool_cse_leaves_bottom_rows_and_idle_droplet_alone(self):
        from collections import Counter
        from controllers.zju_global import validate_bench_stages,THROATS
        sources=POOLS-{412}
        p=build_letter(sources,'CSE')
        counts=Counter(v[0] for v in p.pulls.values())
        self.assertEqual(set(counts),sources)
        self.assertEqual(sum(counts.values()),31)
        self.assertLessEqual(max(counts.values()),7)
        self.assertEqual(p.hold_ids,{THROATS[s] for s in sources})
        self.assertEqual(len(set(p.positions_at(p.length-1).values())),31)
        for k in range(p.length):
            for _,_,active in p.electrical_stages(k):
                self.assertFalse(active & (set(range(341,401))|{411,412,405,406}))
        self.assertGreater(max(len(p.moved_at(k)) for k in range(p.length)),1)
        validate_bench_stages(p,p.hold_ids)

    def test_zju_preserves_recorded_recipe_when_six_pools_match(self):
        plan=build_letter(POOLS,'ZJU')
        old=load_plan()
        self.assertEqual(plan.routes,old.routes)
        self.assertEqual(plan.bind_initial(set()).electrical_stages(0),old.electrical_stages(0))

    def test_cse_holds_only_selected_outlets_after_a_confirmed_off_start(self):
        plan=build_letter(POOLS,'CSE')
        run=plan.bind_initial(set())
        self.assertFalse(run.hold_ids)
        self.assertEqual(run.routes,plan.routes)
        sequence=ZjuSequence(run,.1)
        for k in range(plan.length):
            self.assertEqual(run.electrical_stages(k),plan.electrical_stages(k))
            at=4.*k
            if k:self.assertIsNone(sequence.next_request(at))
            cmd=sequence.next_request(at,True)
            self.assertEqual(getattr(cmd,'active',cmd),plan.electrical_stages(k)[0][2])
            sequence.applied(cmd,at+.1)
            if sequence.transfer_ack_at is not None:
                self.assertIsNone(sequence.next_request(at+1))
                release=sequence.next_request(at+1.2)
                self.assertEqual(release.active,plan.active_at(k))
                sequence.applied(release,at+1.3)
            self.assertEqual(sequence.index,k+1)
        for baseline in ({405},{406},{91},{192}):
            with self.assertRaises(ValueError):plan.bind_initial(baseline)

    def test_refill_does_not_force_excluded_outlets_on(self):
        from controllers.zju_refill import Refill
        plan=SimpleNamespace(run_outlets={411},active_at=lambda _:frozenset({411}))
        refill=Refill(plan,0)
        self.assertFalse(refill.reason({387:1},50,0))
        self.assertTrue(refill.reason({415:1},50,0))

    def test_operator_layout_fake_ack_and_stale_source_gate(self):
        from main import STM32MatrixController
        from controllers.live_letter_preview import LiveObserver
        from dmf.vision.live_array_sites import Window,POOLS as ALL,PRESENT,CLEAR
        from controllers.bench_layout_plan import KIND,build_layout
        from dmf.layout import cell_from_electrode_id
        plan=build_layout([43,203],[],[47,207],[],[])
        root=tk.Tk();root.withdraw();a=STM32MatrixController(root,operator_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            a.open_loop_output_root=Path(tmp)
            a.is_connected=True;a.ser=SimpleNamespace(write=lambda _:None,close=lambda:None,is_open=True,in_waiting=0)
            stream=a.electrode_event_stream;stream.emit(dict(event='all_off_confirmed'))
            a._letter_observer=LiveObserver(a)
            desk=a.layout_desk;desk.plan=plan;desk.goals={47,207};desk.detecting=True;desk.window=Window()
            from controllers.bench_layout_desk import MANUAL
            desk.mode.set(MANUAL)
            states={i:PRESENT if i in {43,203} else CLEAR for i in (*range(1,401),*ALL)}
            a.open_loop_kind_var.set(KIND);a.on_open_loop_kind_changed()
            def fresh():
                now=time.perf_counter_ns();desk.window.rows.clear()
                for j in range(5):
                    t=now-(4-j)*125000000
                    desk.window.add('desk',('test',1),j,t,t,states)
                a._latest_camera_packet=SimpleNamespace(video_id='test',timing=SimpleNamespace(
                    capture_epoch=1,capture_frame_id=4,receive_perf_counter_ns=now),image_bgr=None)
            calls=[]
            def apply(changes):
                calls.append(dict(changes))
                with stream.lock:
                    stream.active.difference_update(i for i,v in changes.items() if not v)
                    stream.active.update(i for i,v in changes.items() if v)
                return SimpleNamespace(applied=True,sequence=len(calls),error='')
            try:
                with patch.object(a,'_watch_letter'),patch.object(a.electrode_transactions,'apply_changes',side_effect=apply),patch(
                        'controllers.open_loop_controller.messagebox.askyesno',return_value=False) as consent:
                    self.assertFalse(a._bench_letter_action('step'))
                    consent.assert_not_called()
                    a.camera_running=True;fresh()
                    desk.frozen=desk.snapshot()
                    self.assertIsNotNone(a.precheck_open_loop())
                    consent.assert_not_called()
                    self.assertFalse(a._timed_mix_owned)
                    self.assertEqual(calls,[])
                    self.assertEqual(tuple(a.open_loop_kind_combo['values']),('视觉路径规划','开环路径规划','多组四宫格'))
                    self.assertEqual(a.open_loop_kind_combo.get(),'视觉路径规划')
                    self.assertEqual(a.open_loop_start_btn.cget('text'),'开始执行')
                    fresh()
                    self.assertFalse(a._bench_letter_action('step'))
                    self.assertEqual(calls,[])
                    consent.return_value=True;fresh()
                    self.assertFalse(a._bench_letter_action('start'))
                    self.assertTrue(a._bench_letter_action('step'))
                    a._bench_letter_action('pause')  # pending phase 0 ACK
                    a._timed_mix_worker.join(2);a._timed_mix_tick()
                    self.assertEqual(a._timed_mix.index,1)
                    self.assertEqual(a._active_electrode_ids(),plan.active_at(0))
                    self.assertTrue(a._timed_mix.suspended)
                    a._zju_restore_matched(0,operator=True)
                    self.assertIsNone(a._timed_mix.operator_next)
                    a._timed_mix.deadline=0
                    a._timed_mix_tick();self.assertEqual(len(calls),1)
                    self.assertTrue(a._bench_letter_action('step'))
                    a._timed_mix_worker.join(2);a._timed_mix_tick()
                    self.assertEqual(a._active_electrode_ids(),plan.active_at(1))
                    self.assertFalse(a._queue_open_loop_manual({18:1}))
                    a._bench_letter_action('pause')
                    self.assertTrue(a._timed_mix.suspended)
                    self.assertEqual(a.bench_pause_btn.cget('text'),'恢复')
                    self.assertFalse(a._operator_route_action(a.step_open_loop))
                    phase=a._timed_mix.index
                    desk.click(cell_from_electrode_id(18))
                    a._timed_mix_worker.join(2);a._timed_mix_tick()
                    self.assertEqual(a._timed_mix.index,phase)
                    self.assertEqual(calls[-1],{18:1})
                    a._zju_restore_matched(phase-1,operator=True)
                    a._timed_mix_worker.join(2);a._timed_mix_tick()
                    self.assertIsNone(a._timed_mix.operator_next)
                    self.assertFalse(a._timed_mix.clock_enabled)
                    self.assertEqual(a._timed_mix.index,phase)
                    from controllers.bench_layout_desk import CLOCK
                    desk.mode.set(CLOCK);desk.sync_actions()
                    self.assertTrue(a.bench_step_btn.instate(['disabled']))
                    self.assertFalse(a._bench_letter_action('step'))
                    a._bench_letter_action('start')
                    self.assertTrue(a._timed_mix.clock_enabled)
                    self.assertFalse(a.step_open_loop())
                    a._timed_mix.deadline=time.monotonic()-.5
                    a._timed_mix_tick();a._timed_mix_worker.join(2);a._timed_mix_tick()
                    self.assertEqual(a._timed_mix.index,phase+1)
                    manifest=json.loads((a._open_loop_output_dir/'manifest.json').read_text(encoding='utf8'))
                    self.assertEqual(manifest['settings']['pattern'],'自由布局')
            finally:
                a.stop_timed_mixing();a.camera_running=False;a.is_connected=False;a.ser=None;a.on_close()
