import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from validation.chapter3_recording_audit import review_legacy_contacts, sample_clock, stats


class AuditTests(unittest.TestCase):
    def test_real_time_domain_only(self):
        self.assertEqual(sample_clock([(1,0,10),(1,2,500000010)]), .5)
        for keys in ([(1,0,10),(2,1,15)], [(1,0,10)]*2, [(1,2,15),(1,3,14)]):
            with self.assertRaises(ValueError):
                sample_clock(keys)
        self.assertIsNone(stats([])["p95"])

    def test_old_milestones_cannot_produce_strict_confirmation(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)/"contact.json"
            video = p.with_suffix(".avi")
            ev = dict(event="continuous_confirmation",capture_epoch=3,sdk=7,capture_ns=123,
                      avi_frame=8,inner_px=0,nominal_px=5)
            p.write_text(json.dumps(dict(video=str(video),control_output=False,events=[ev])),encoding="utf8")
            result = review_legacy_contacts(p,video,{(3,7,123):8})
            self.assertFalse(result["formal_ready"])
            self.assertIn("boundary_uncertain",result["events"][0]["veto"])
            with self.assertRaises(ValueError):
                review_legacy_contacts(p,video,{(3,7,124):8})
