import unittest
from types import SimpleNamespace

import numpy as np

from dmf.vision.task_regions import TaskBinding
from dmf.experiment.mvs_recording import RawFrame


class ChipExtentTests(unittest.TestCase):
    def test_all_electrodes_including_periphery_in_native_coordinates(self):
        p=SimpleNamespace(image_bgr=np.empty((100,120,3),np.uint8),video_id='mount')
        polygons=dict.fromkeys(range(1,421),((12.5,10.),(41.,30.),(20.,20.)))
        polygons[420]=((50.,60.),(65.4,65.2),(58.,67.))
        b=TaskBinding(polygons,(120,100),'mount','hash')
        self.assertEqual(b.chip_roi(p),(12,10,55,58))
        p.video_id='other'
        with self.assertRaises(ValueError):b.chip_roi(p)
        p.video_id='mount'
        polygons[420]=((130.,60.),(65.,65.),(58.,67.))
        with self.assertRaises(ValueError):b.chip_roi(p)
        del polygons[420]
        with self.assertRaises(ValueError):b.chip_roi(p)

    def test_record_and_preview_share_only_the_same_raw_frame(self):
        f=RawFrame(b'raw',dict(width=2,height=2,pixel_type=1),2,2)
        def convert(*args):return np.zeros((2,2,3),np.uint8)
        a=f.bgr(convert,None)
        self.assertIs(a,f.bgr(convert,None))
        self.assertFalse(a.flags.writeable)
        other=RawFrame(f.pixels,f.metadata,2,2)
        self.assertIsNot(a,other.bgr(convert,None))
