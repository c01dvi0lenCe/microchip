import unittest

import numpy as np

from validation.review_leading_contact import copper_bounds, marks


class LeadingContactReviewTests(unittest.TestCase):
    def test_reference_is_target_specific_and_nested(self):
        rgb=np.zeros((90,90,3),dtype=np.uint8)
        rgb[20:40,10:30,2]=50
        rgb[20:40,32:52,2]=50
        outer,nominal,inner,_=copper_bounds(rgb,(40,30),20)
        self.assertTrue(inner[30,40])
        self.assertFalse(outer[30,20])
        self.assertTrue(np.all(inner<=nominal) and np.all(nominal<=outer))
        with self.assertRaises(ValueError):
            copper_bounds(rgb,(70,70),20)

    def test_first_event_is_not_confirmation(self):
        frames=[dict(valid=True,avi=i,sdk=i,ns=125_000_000*i,epoch=1,
                     nominal_px=5,inner_px=0) for i in range(5)]
        self.assertEqual(marks(frames,'nominal_px'),(0,4))
        self.assertEqual(marks(frames),(None,None))
        for interruption in [dict(valid=False),dict(epoch=2),dict(sdk=9),dict(nominal_px=0)]:
            broken=[*frames[:2],dict(frames[2],**interruption),*frames[3:]]
            self.assertEqual(marks(broken,'nominal_px'),(0,None))
