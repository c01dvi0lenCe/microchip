import csv
import json
from pathlib import Path
import tempfile
import time
import unittest

import cv2
import numpy as np

from dmf.experiment.sources import LiveSource
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.task_regions import TaskRegion
from tests.test_mvs_recording_worker import RecordingSdk, synthetic_camera
from tests.test_priority_vision import Predictor


class PatternSdk(RecordingSdk):
    def MV_CC_GetImageBuffer(self, out, timeout):
        code = super().MV_CC_GetImageBuffer(out, timeout)
        if code == 0:
            frame = out.stFrameInfo.nFrameNum
            pixels = np.ctypeslib.as_array(self.pool).reshape(self.side, self.side)
            pixels.fill(200)
            for left, offset in ((0, 0), (64, 2)):
                x = left + 8 * ((frame + offset) % 6)
                pixels[8:24, x:x+16] = 24
        return code


class LinkedCaptureEpochTests(unittest.TestCase):
    def test_reset_and_two_saved_roi_masks_match_decoded_recording(self):
        sdk = PatternSdk(side=128)
        camera = synthetic_camera(sdk)
        camera.recording_backend = 'parallel_mjpeg'
        camera.close = lambda: None
        source = LiveSource({'frame_timeout_s': .5}, factory=lambda: camera)
        self.addCleanup(lambda: (source.close(), source.worker.join(3)))
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder)/'capture.avi'
            output = Path(folder)/'detection'
            regions = [TaskRegion('watch1',(0,0,64,64)),TaskRegion('watch2',(64,0,64,64))]
            detector = PriorityVisionDetector(Predictor, output, regions, inspection_enabled=False)
            try:
                sdk.frames.put(675)
                preview = next(source)
                self.assertTrue(detector.submit(preview))
                source.submit_camera_command('start_recording',video).result(3)
                try:
                    for sdk_id in range(4):
                        sdk.frames.put(sdk_id)
                        packet = next(source)
                        self.assertGreater(packet.capture_key[0], preview.capture_key[0])
                        self.assertEqual(packet.capture_identity, sdk_id)
                        self.assertTrue(detector.submit(packet))
                        self.assertFalse(detector.submit(packet), 'same-epoch duplicate')
                        self.assertFalse(detector.submit(preview), 'late preview frame')
                        seen = set()
                        deadline = time.monotonic()+2
                        while len(seen)<2 and time.monotonic()<deadline:
                            item = detector.poll_result()
                            if item and item.packet.capture_key == packet.capture_key:
                                self.assertTrue(item.data_valid, item.reason)
                                seen.add(item.region_id)
                            else:
                                time.sleep(.002)
                        self.assertEqual(seen, {'watch1','watch2'})
                finally:
                    source.submit_camera_command('stop_recording').result(3)
                sdk.frames.put(0)
                after = next(source)
                self.assertGreater(after.capture_key[0],packet.capture_key[0])
                self.assertTrue(detector.submit(after))
                self.assertFalse(detector.submit(packet))
            finally:
                detector.finish()
                detector.worker.join(3)
            self.assertFalse(detector.worker.is_alive())
            with video.with_suffix('.timestamps.csv').open(encoding='utf-8') as f:
                stamps = {(r['capture_epoch'],r['sdk_frame_number'],r['host_receive_perf_counter_ns']):
                          int(r['video_frame_index']) for r in csv.DictReader(f)}
            self.assertEqual(len(stamps),4)
            cap = cv2.VideoCapture(str(video))
            try:
                frames = [cap.read()[1] for _ in range(4)]
                self.assertFalse(cap.read()[0])
            finally:
                cap.release()
            matched = set()
            with (output/'regions.csv').open(encoding='utf-8') as f:
                for row in csv.DictReader(f):
                    key = row['capture_epoch'],row['capture_identity'],row['host_receive_perf_counter_ns']
                    if key not in stamps:
                        self.assertNotEqual(key[0], str(packet.capture_key[0]))
                        continue
                    idx = stamps[key]
                    x,y,w,h = json.loads(row['roi'])
                    mask = cv2.imdecode(np.fromfile(output/row['mask_path'], np.uint8), cv2.IMREAD_GRAYSCALE)
                    expected = np.where(frames[idx][y:y+h,x:x+w,0]<50,255,0).astype(np.uint8)
                    np.testing.assert_array_equal(mask, expected)
                    matched.add((row['region_id'],idx))
            self.assertEqual(matched, {(r.region_id,i) for r in regions for i in range(4)})
