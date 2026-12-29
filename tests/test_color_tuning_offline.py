import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from validation.color_accept_file import inspect_file
from validation.color_tuning_acceptance import measures
from validation.color_tuning_trial import supervision, TRAIN_VIDEOS
from dmf.vision.image_io import write_image


class AppearanceTrialTests(unittest.TestCase):
    def test_reject_holdout_even_with_approved_contour(self):
        with self.assertRaises(ValueError):
            supervision(dict(id="W05", video="test.avi", identity="样品液滴", boundary="贴合"),
                        np.ones((512, 512), np.uint8))

    def test_partial_annotation_does_not_mark_rest_as_empty(self):
        draft = np.zeros((512, 512), np.uint8)
        draft[244:269, 244:269] = 255
        fg, valid = supervision(dict(id="W01", video=next(iter(TRAIN_VIDEOS)),
                                     identity="样品液滴", boundary="贴合"), draft)
        self.assertEqual((fg[255,255], valid[255,255]), (1, 1))
        self.assertEqual((fg[255,241], valid[255,241]), (0, 1))
        self.assertEqual(valid[200,300], 0)

    def test_central_object_score_and_unapproved_diagnostic(self):
        gt = np.zeros((512,512), np.uint8)
        gt[200:260,200:260] = 255
        mask = gt.copy()
        mask[400:440,20:60] = 255
        r = dict(identity="样品液滴", boundary="贴合")
        self.assertEqual(measures("W05",r,mask,gt)["best_object_iou"], 1)
        mask[220:280,120:150] = 255
        res = measures("N02", dict(identity="样品液滴", boundary="不确定"), mask, gt)
        self.assertNotIn("best_object_iou", res)
        self.assertEqual(res["probe_fraction"], [1, 1, 0])

    def test_no_chip_is_unknown_and_photo_or_avi_keeps_the_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            frame = np.zeros((128,128,3), np.uint8)
            png = folder / "图片.png"
            self.assertTrue(write_image(png, frame))
            with self.assertRaises(ValueError):
                inspect_file(png, 1, (), folder / "output")
            avi = folder / "vid.avi"
            w = cv2.VideoWriter(str(avi), cv2.VideoWriter_fourcc(*"MJPG"), 8, (128,128))
            self.assertTrue(w.isOpened())
            for intensity in (0,80,160):
                w.write(frame + intensity)
            w.release()
            with patch("validation.color_accept_file.scan", side_effect=AssertionError):
                dest, rec = inspect_file(avi, 2, (), folder / "output")
                self.assertFalse(rec["field_located"])
                self.assertEqual(rec["avi_index_zero_based"], 2)
                self.assertNotIn("new", rec)
                self.assertEqual(json.loads((dest/"result.json").read_text("utf8")), rec)
                self.assertEqual(cv2.mean(cv2.imdecode(np.fromfile(dest/"source.png",np.uint8),1))[0],160)
                with self.assertRaises(ValueError):
                    inspect_file(avi, 3, (), folder / "output")
