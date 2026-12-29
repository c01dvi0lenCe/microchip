"""No camera, serial port or electrode output in any of these checks."""
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.empty_board import BackgroundMismatch, EmptySeries
from tests.test_auto_move import board


class EmptySeriesTests(unittest.TestCase):
    def test_distinct_sdk_frames_median_and_not_reused_across_sessions(self):
        s=EmptySeries(('live',1),0)
        for n in range(1,9):
            t=n*125_000_000
            im=np.full((32,32,3),98+n,np.uint8)
            result=s.add(s.domain,n,t,im,np.eye(3))
            if n<8:
                self.assertIsNone(result)
                self.assertIsNone(s.add(s.domain,n,t,im,np.eye(3)))
        self.assertTrue(np.all(result==102))
        for domain,frame,stamp in [(('live',2),9,t+1),(s.domain,8,t+1),(s.domain,9,t-1),(s.domain,9,t+800_000_000)]:
            with self.assertRaises(ValueError):s.add(domain,frame,stamp,im,np.eye(3))

    def test_moved_board_or_moving_obstruction_rejected(self):
        rect=np.full((200,200,3),120,np.uint8)
        s=EmptySeries(('live',2),10)
        s.add(s.domain,10,20,rect,np.eye(3))
        moved=np.eye(3);moved[0,2]=10
        with self.assertRaises(BackgroundMismatch):s.add(s.domain,11,30,rect,moved)
        bad=rect.copy();bad[60:120,70:160]=20
        with self.assertRaises(ValueError):s.add(s.domain,11,30,bad,np.eye(3))


class EmptyDeskTests(unittest.TestCase):
    def test_operator_record_detect_recording_and_moved_chip(self):
        from main import STM32MatrixController
        from controllers.live_letter_preview import LiveObserver
        root=tk.Tk();root.withdraw()
        a=STM32MatrixController(root,operator_only=True)
        try:
            desk=a.layout_desk;watch=a._letter_observer=LiveObserver(a)
            desk.visible=True;a.camera_running=True
            start=time.perf_counter_ns();now=[start];im=board()
            def deliver(n, image=im, recording=False):
                now[0]=start+n*125_000_000
                a._latest_camera_packet=FramePacket('live',n,0,'fake',image,
                    FrameTiming(capture_frame_id=n,receive_perf_counter_ns=now[0],capture_epoch=7,
                                recording_path='segment.avi' if recording else None))
            with patch.object(watch.pool,'submit',side_effect=lambda fn,*args:fn(*args)),patch.object(
                    a,'_watch_letter'),patch.object(root,'after',return_value=None),patch.object(
                    a.electrode_transactions,'apply_changes') as hardware,patch.object(
                    watch,'layout_sites',return_value=({},{},{},set())) as model,patch(
                    'time.perf_counter_ns',side_effect=lambda:now[0]),patch(
                    'tkinter.messagebox.askyesno',return_value=True):
                deliver(0);desk.capture_reference()
                for i in range(1,9):
                    deliver(i);watch.tick();watch.tick()
                model.assert_not_called()
                self.assertEqual(desk.bg_text.get(),'空背景：已就绪')
                original=desk.reference
                a._toggle_readonly_detection()
                self.assertTrue(desk.detecting);self.assertIsNone(a._vision_detector)
                for i,recording in ((9,False),(10,True),(11,False)):
                    deliver(i,recording=recording);watch.tick();watch.tick()
                    self.assertIs(desk.reference,original)
                self.assertEqual(model.call_count,3)
                shifted=cv2.warpAffine(im,np.float32([[1,0,12],[0,1,0]]),(840,680))
                deliver(12,shifted);watch.tick();watch.tick()
                self.assertIsNone(desk.reference)
                self.assertEqual(desk.bg_text.get(),'空背景：需重采')
                hardware.assert_not_called()
        finally:
            a.camera_running=False;a.on_close()
