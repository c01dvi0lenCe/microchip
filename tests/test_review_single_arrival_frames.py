import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from validation.review_single_arrival_frames import compare, read, write_csv


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p=Path(tmp.name)

    def setup_inputs(self, flags, **overrides):
        p=self.p
        def put(name,obj):
            (p/name).write_text(json.dumps(obj),encoding="utf8")
        put("summary.json",dict(seq=1,video_sha256="V",design_sha256="H",route=[1,2,3],B_applied_ns=11))
        put("source.json",dict(sha256="V",map_sha256="H",route=[1,2,3]))
        ref=dict(seq=1,video_sha256="V",route=[1,2,3],ranges=[[0,1,"not_arrived"],[2,2,"uncertain"],[3,3,"arrived"]])
        put("labels.json",ref|overrides)
        src=[dict(avi=i,sdk=2*i,receive_ns=10+i*2,after_B_ack=i>0) for i in range(4)]
        write_csv(p/"source_index.csv",src)
        write_csv(p/"frames.csv",[dict(**r,used_ns=r["receive_ns"]+1,valid=True,
            b_candidate=True,b_confirmed=flag,formal_state="Unknown") for r,flag in zip(src,flags)])

    def score(self):
        with contextlib.redirect_stdout(io.StringIO()):
            compare(self.p,self.p,self.p/"labels.json",self.p/"out")
        return read(self.p/"out"/"comparison.json")

    def test_no_confirmation_is_missing_not_zero_delay(self):
        self.setup_inputs([False]*4)
        s=self.score()
        self.assertIsNone(s["first_confirmation"])
        self.assertIsNone(s["source_frame_offset_from_first_yes_ms"])
        self.assertEqual(s["missing_sdk_after_ack"],2)

    def test_ambiguous_is_neither_true_arrival_nor_definite_false(self):
        self.setup_inputs([True,False,True,True])
        s=self.score()
        self.assertEqual(s["first_confirmation"],2)
        self.assertEqual(s["confirmed_on_uncertain"],1)
        self.assertEqual(s["confirmed_on_definite_no"],0)

    def test_definite_early_report_is_not_hidden(self):
        self.setup_inputs([False,True,False,False])
        self.assertEqual(self.score()["confirmed_on_definite_no"],1)

    def test_rejects_other_step_from_same_video(self):
        self.setup_inputs([False]*4,seq=2)
        with self.assertRaises(ValueError):self.score()

    def test_rejects_overlapping_labels(self):
        self.setup_inputs([False]*4,ranges=[[0,3,"arrived"],[2,2,"uncertain"]])
        with self.assertRaises(ValueError):self.score()
