import unittest
from types import SimpleNamespace

import cv2
import numpy as np

from dmf.vision.motion_priority import MotionPriority
from dmf.vision.move_review import OpticalMoveReview
from validation.review_motion_replay import cadence_windows


class SamplingTests(unittest.TestCase):
    def test_only_the_bounded_rule_accepts_five_spaced_samples(self):
        sdks=(202,204,207,209,212)
        rows=[(s,0,True,True) for s in sdks]
        stamps={s:(1,(s-202)/19.24) for s in sdks}
        self.assertFalse(cadence_windows(rows,stamps,adjacent=True))
        self.assertEqual(len(cadence_windows(rows,stamps,adjacent=False)),1)
        stale=rows.copy();stale[2]=(207,0,True,False)
        self.assertFalse(cadence_windows(stale,stamps,adjacent=False))
        stamps[212]=(1,2.)
        self.assertFalse(cadence_windows(rows,stamps,adjacent=False))


class MotionPriorityTests(unittest.TestCase):
    def setUp(self):
        self.watch=MotionPriority()
        self.tracks={str(i):SimpleNamespace(region=SimpleNamespace(roi=(i*40,0,40,40)))
                     for i in range(24)}

    def frame(self,sdk,shift=(),epoch=1):
        im=np.full((40,960,3),140,np.uint8)
        for i in range(24):cv2.circle(im,(40*i+17+(4 if i in shift else 0),20),8,(4,4,4),-1)
        self.watch.inspect(SimpleNamespace(image_bgr=im,capture_key=(epoch,sdk),timestamp_s=sdk/8),self.tracks)
        return self.watch.select(self.tracks,8,6)

    def test_six_movers_and_fair_static_audits(self):
        self.frame(0)
        active=set(list(self.tracks)[-6:]);seen=set()
        for i in range(1,13):
            self.frame(i,range(18,24))
            ids=self.watch.selected
            self.assertTrue(active.issubset(ids))
            self.assertEqual(len(ids),8)
            seen.update(set(ids)-active)
        self.assertGreaterEqual(len(seen),12)
        self.assertTrue(self.watch.quiet_since['0']<=0)
        self.assertGreater(self.watch.quiet_since['23'],0)

    def test_breaks_quiet_evidence_on_missing_frame_and_epoch(self):
        self.frame(0);self.frame(1);self.frame(3)
        self.assertEqual(self.watch.quiet_since['0'],3/8)
        self.frame(4,range(7));self.assertTrue(self.watch.overloaded)
        self.frame(5,epoch=2);self.assertFalse(self.watch.active)

    def test_missing_sdk_may_wake_a_mover_but_never_bridges_identity(self):
        self.frame(0);self.frame(2,{23})
        self.assertIn('23',self.watch.active)
        self.assertEqual(self.watch.quiet_since['0'],2/8)


class OpticalReviewTests(unittest.TestCase):
    def setUp(self):
        corners=((0,0),(400,0),(400,400),(0,400))
        self.field=SimpleNamespace(corners=corners,pitch=20)
        self.review=OpticalMoveReview(corners,[(1,2)],dict(eta_arr=.75,arrival_frames=5,
                                      arrival_duration_s=.25,arrival_max_centroid_span_mm=.5))

    def look(self,sdk,x,name='D1',age=.01,epoch=1):
        ns=(sdk+1)*125_000_000
        p=SimpleNamespace(capture_key=(epoch,sdk),timing=SimpleNamespace(receive_perf_counter_ns=ns))
        mask=np.zeros((24,54),np.uint8);mask[6:15,x-4:x+5]=255
        r=SimpleNamespace(region_id=name,packet=p,data_valid=True,roi=(0,0,54,24),mask=mask,
                          components=[dict(component_id=1,centroid_px=(x,10),bbox_xywh=(x-4,6,9,9),area_px=81)])
        return self.review.observe([r],{name:'following'},self.field,clock=lambda:ns+int(age*1e9))

    def test_causal_once_only_rejects_substituted_id_tail_and_stale_frames(self):
        for i in range(2):self.look(i,10)
        for i in range(2,9):self.assertFalse(self.look(i,30,name='D2'))
        for i in range(9,17):self.assertFalse(self.look(i,24))  # includes shared boundary at x=20
        for i in (18,19,21,22,23,24):self.assertFalse(self.look(i,30))
        self.assertFalse(self.look(25,30,age=.3))
        for i in range(26,30):self.assertFalse(self.look(i,30))
        event,=self.look(30,30)
        self.assertEqual((event['first_sdk'],event['last_sdk']),(26,30))
        self.assertFalse(event['control_output'])
        self.assertFalse(self.look(31,30))

    def test_epoch_or_pose_change_invalidates_pending_step(self):
        self.look(0,10);self.look(1,10);self.look(2,30,epoch=2)
        self.assertTrue(self.review.invalid)
        self.setUp();self.field.corners=((20,0),(420,0),(420,400),(20,400))
        self.look(0,10);self.assertTrue(self.review.invalid)
