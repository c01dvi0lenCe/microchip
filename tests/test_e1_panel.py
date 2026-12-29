import time
import tkinter as tk
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS

import numpy as np

from controllers.e1_panel import show, stop
from dmf.recording import ElectrodeEventStream


class SinglePanelTest(unittest.TestCase):
    def test_real_widgets_one_route_no_camera_or_serial(self):
        try:root=tk.Tk()
        except tk.TclError as exc:self.skipTest(str(exc))
        root.withdraw()
        field=NS(corners=((0,0),(400,0),(400,400),(0,400)),pitch=20)
        stream=ElectrodeEventStream()
        with TemporaryDirectory() as tmp:
            d=NS(footprint=field,auto_move=True,worker=NS(is_alive=lambda:True))
            app=NS(root=root,_vision_detector=d,electrode_event_stream=stream,log=lambda _:None,
                _vision_output_root=Path(tmp),vision_package_var=tk.StringVar(root,value="fixture"),
                _latest_camera_packet=NS(image_bgr=np.zeros((400,400,3),np.uint8),capture_key=(1,1)))
            try:
                show(app);w=app._e1_window;w.withdraw()
                entries=[v for f in w.winfo_children() for v in f.winfo_children() if v.winfo_class()=="TEntry"]
                buttons={v.cget("text"):v for f in w.winfo_children() for v in f.winfo_children()
                         if v.winfo_class()=="TButton"}
                entries[0].insert(0,"22-42-62");buttons["开始只读任务"].invoke()
                end=time.monotonic()+4
                while not getattr(app,"_e1_active",None) and time.monotonic()<end:
                    root.update();time.sleep(.01)
                self.assertIsNotNone(app._e1_active)
                s=d.e1;self.assertEqual(s.routes,((22,42,62),));self.assertEqual(s.count,1)
                self.assertIsNone(s.geometry)
                self.assertEqual(len(stream.listeners),1)
                buttons["结束任务"].invoke()
                self.assertTrue(s.closed);self.assertFalse(stream.listeners)
                self.assertTrue((s.log.path/"observations.jsonl").is_file())
            finally:
                stop(app);root.destroy()
