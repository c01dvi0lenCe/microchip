import json
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from main import STM32MatrixController
from controllers.zju_global import KIND, load_plan


class CheckpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = load_plan()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = a = STM32MatrixController(self.root)
        a.open_loop_output_root = Path(self.tmp.name)
        a.open_loop_kind_var.set(KIND)
        a.on_open_loop_kind_changed()
        a.mode_var.set('实物')
        a.is_connected = True
        a.ser = SimpleNamespace(close=lambda: None, is_open=True, in_waiting=0)
        self.stream = a.electrode_event_stream
        self.stream.emit(dict(event='all_off_confirmed'))
        self.source = a.open_loop_output_root / 'prior'
        self.source.mkdir()
        self.manifest = self.source / 'manifest.json'
        self.manifest.write_text(json.dumps(dict(control_mode='manual_global_open_loop',
            simulation=False, routes=dict(self.plan.routes), settings=dict(
                dispense_rule='six_held_outlets_two_straight_release_first_only_v8',
                always_on_outlets=sorted(self.plan.active_at(0)),overlap_hold_after_ack_s=1))), encoding='utf8')
        self.calls = []
        def ack(changes):
            self.calls.append(dict(changes))
            self.stream.emit(dict(event='applied', changes=changes))
            return SimpleNamespace(applied=True, sequence=len(self.calls))
        self.send = self.enter_patch(patch.object(a.electrode_transactions,'apply_changes',side_effect=ack))
        self.enter_patch(patch.object(a.electrode_transactions,'all_off',side_effect=AssertionError('unexpected reset')))

    def enter_patch(self, obj):
        self.addCleanup(obj.stop)
        return obj.start()

    def tearDown(self):
        self.app.stop_timed_mixing()
        self.app.is_connected=False
        self.app.ser=None
        self.app.on_close()
        self.tmp.cleanup()

    def resume(self, phase, stretch, effect=None):
        with patch('controllers.open_loop_controller.choose_checkpoint',side_effect=effect,
                   return_value=(phase, stretch)):
            return self.app.resume_zju_checkpoint()

    def drain(self):
        if self.app._timed_mix_worker is not None:
            self.app._timed_mix_worker.join(2)
        self.app._timed_mix_tick()

    def test_attach_23_holds_without_replay_then_one_click_starts_24(self):
        self.stream.active=set(self.plan.active_at(23))
        self.assertTrue(self.resume(23,False))
        a=self.app
        self.assertEqual(self.calls,[])
        self.assertEqual(a._timed_mix.index,24)
        a._timed_mix.deadline=0
        self.assertTrue(a.step_open_loop())
        self.drain()
        self.assertIsNotNone(a._timed_mix.transfer_ack_at)
        self.assertEqual(len(self.calls),1)

    def test_stretched_24_only_releases_14_on_click(self):
        a=self.app
        self.stream.active=set(self.plan.electrical_stages(24)[0][2])
        self.assertTrue(self.resume(24,True))
        with patch('time.monotonic',return_value=time.monotonic()+3):
            a._timed_mix_tick()
            self.assertFalse(self.calls)
            self.assertTrue(a.step_open_loop())
            self.assertFalse(a.step_open_loop())
            self.drain()
            self.assertEqual(self.calls,[{14:0}])
            self.assertEqual(a._timed_mix.index,25)
            self.assertFalse(a.step_open_loop())
            a._timed_mix_tick()
            self.assertEqual(len(self.calls),1)

    def test_after_reconnect_builds_only_selected_hold_and_waits(self):
        before=self.manifest.read_bytes()
        self.assertTrue(self.resume(24,True))
        self.assertFalse(self.app.step_open_loop())
        self.drain()
        self.assertEqual(self.calls,[dict.fromkeys(self.plan.electrical_stages(24)[0][2],1)])
        self.assertFalse(self.app.step_open_loop())
        self.assertEqual(self.app._open_loop_journal.manifest['settings']['checkpoint']['phase'],24)
        self.assertEqual(self.manifest.read_bytes(),before)

    def test_settled_24_waits_for_25(self):
        self.stream.active=set(self.plan.active_at(24))
        self.assertTrue(self.resume(24,False))
        self.assertEqual(self.app._timed_mix.index,25)
        self.assertFalse(self.calls)
        self.app._timed_mix.deadline=0
        self.assertTrue(self.app.step_open_loop())
        self.drain()
        self.assertEqual(self.app._timed_mix.index,25)
        self.assertIsNotNone(self.app._timed_mix.transfer_ack_at)
        self.assertEqual(self.stream.active,self.plan.electrical_stages(25)[0][2])

    def test_wrong_phase_unknown_pending_cancel_and_stale_confirmation_are_inert(self):
        self.stream.active=set(self.plan.electrical_stages(24)[0][2])
        self.assertFalse(self.resume(23,False))
        self.assertFalse(self.resume(24,False))
        self.stream.known=False
        self.assertFalse(self.resume(24,True))
        self.stream.known=True
        self.stream.pending.add('busy')
        self.assertFalse(self.resume(24,True))
        self.stream.pending.clear()
        self.assertFalse(self.resume(24,True,lambda *args:None))
        def reset(*args):
            self.stream.emit(dict(event='all_off_confirmed'))
            return (24,True)
        self.assertFalse(self.resume(24,True,reset))
        self.assertFalse(self.calls)
        self.assertFalse(self.app._timed_mix_owned)

    def test_failed_restore_no_follow_on_step(self):
        self.send.side_effect=lambda _: SimpleNamespace(applied=False,error='timeout')
        self.assertTrue(self.resume(23,False))
        self.drain()
        self.assertTrue(self.app.hardware_state_uncertain)
        self.assertFalse(self.app.step_open_loop())
        self.assertEqual(self.send.call_count,1)

    def test_incompatible_or_missing_recipe_never_submits(self):
        self.manifest.write_text('{}',encoding='utf8')
        self.assertFalse(self.resume(24,True))
        self.assertFalse(self.calls)

    def test_gui_button_and_phase_picker(self):
        from tkinter import simpledialog
        self.stream.active=set(self.plan.electrical_stages(24)[0][2])
        def confirm(dialog, window=None):
            self.assertEqual(dialog.combo.get(),'第 24 拍 · 拉伸中，未收尾')
            self.assertIn('关闭 [14]',dialog.detail.get())
            dialog.checked.set(True)
            dialog.ok()
        # Exercise the real widgets offscreen without a nested interactive window.
        with patch.object(simpledialog,'_place_window'),patch.object(simpledialog.Dialog,'wait_visibility'), \
                patch.object(simpledialog.Dialog,'grab_set'),patch.object(simpledialog.Dialog,'wait_window',confirm):
            self.app.zju_checkpoint_btn.invoke()
        self.assertTrue(self.app._timed_mix_owned,self.app.open_loop_status_var.get())
        self.assertEqual(self.app.open_loop_step_btn.cget('text'),'仅收尾本拍')
        self.assertFalse(self.calls)
