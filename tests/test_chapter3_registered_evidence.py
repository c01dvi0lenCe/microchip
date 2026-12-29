from dataclasses import replace
from types import SimpleNamespace as NS
import unittest

import numpy as np

from dmf.vision.registered_evidence import RegisteredFootprint
from dmf.vision.task_regions import TaskBinding


class RegisteredEvidenceTests(unittest.TestCase):
    def setUp(self):
        shapes = dict.fromkeys(range(1,421), [(60,60),(65,60),(65,65),(60,65)])
        shapes[1] = [(10,20),(19,20),(19,36),(10,36)]
        shapes[2] = [(20,20),(29,20),(29,36),(20,36)]
        shapes[3] = [(30,20),(41,20),(41,36),(30,36),(30,32),(35,32),(35,24),(30,24)]
        self.binding = TaskBinding(shapes, (80,80), "test", "synthetic-fixture")
        self.geo = RegisteredFootprint(self.binding,capture_epoch=7,uncertainty_px=1)
        self.args = dict(droplet="D1", route=(1,2,3), tracking_state="following")

    def obs(self, right):
        mask = np.zeros((40,50),np.uint8)
        mask[17:20,12:right-5] = 255
        width = right-17
        p = NS(video_id="test",capture_key=(7,12),image_bgr=np.zeros((80,80,3),np.uint8))
        return NS(region_id="D1",packet=p,data_valid=True,roi=(5,10,50,40),mask=mask,
                  components=[dict(component_id=1,bbox_xywh=(17,27,width,3),area_px=3*width)])

    def test_concave_edge_not_rectangle_and_tail_still_occupied(self):
        v = self.geo.measure(self.obs(34),**self.args)
        self.assertGreater(v.on_b,0)
        self.assertEqual(v.c_outer,0)
        self.assertEqual(v.occupied,{1,2})
        v = self.geo.measure(self.obs(36),**self.args)
        self.assertGreater(v.c_nominal,0)
        self.assertEqual(v.c_inner,0)
        v = self.geo.measure(self.obs(40),**self.args)
        self.assertGreater(v.c_largest_inner_patch,1)
        self.assertEqual(v.occupied,{1,2,3})
        self.assertTrue(v.occupied <= v.possible_occupancy)

    def test_missing_identity_or_clipped_mask_does_not_mean_empty(self):
        o = self.obs(40)
        self.assertIsNone(self.geo.measure(o,**(self.args|{"droplet":"D2"})))
        self.assertIsNone(self.geo.measure(o,**(self.args|{"tracking_state":"reconfirm"})))
        o.components[0]["bbox_xywh"] = (5,27,23,3)
        self.assertIsNone(self.geo.measure(o,**self.args))
        o.packet.capture_key = (8,12)
        with self.assertRaises(ValueError):
            self.geo.measure(o,**self.args)
        with self.assertRaises(ValueError):
            RegisteredFootprint(replace(self.binding,polygons_px={}),capture_epoch=7,uncertainty_px=1)
