"""Paced offline recorder check. No SDK, camera, serial, or experimental output."""
import argparse
import ctypes
import json
import tempfile
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import cv2
import numpy as np

from dmf.experiment.mvs_camera import _MjpegAvi, convert_mvs_buffer
from dmf.experiment.mvs_recording import RawFrame, RecordingPump
from dmf.recording import RecordingJournal, clock_stamp
from scripts.check_recording_continuity import inspect_recording


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--seconds', type=float, default=32.)
    args = parser.parse_args()
    if args.seconds < 30.1:
        parser.error('use at least 30.1 seconds for the continuity check')
    meta = json.loads(args.source.with_suffix('.recording.json').read_text(encoding='utf-8'))
    fps = float(meta['nominal_playback_fps'])
    cap = cv2.VideoCapture(str(args.source))
    try:
        ok, bgr = cap.read()
        if not ok:
            raise ValueError('cannot read reference image')
    finally:
        cap.release()
    h, w = bgr.shape[:2]
    mosaic = np.empty((h, w), np.uint8)
    for row, col, channel in ((0,0,2), (0,1,1), (1,0,1), (1,1,0)):
        mosaic[row::2,col::2] = bgr[row::2,col::2,channel]
    del bgr
    pixels = SimpleNamespace(PixelType_Gvsp_Mono8=1, PixelType_Gvsp_BayerRG8=2,
                             PixelType_Gvsp_BayerGR8=3, PixelType_Gvsp_BayerGB8=4,
                             PixelType_Gvsp_BayerBG8=5)
    count = round(args.seconds * fps)
    captured = 0
    done = Event()

    def grab(timeout, journal):
        nonlocal captured
        if captured == count:
            done.set()
            time.sleep(min(timeout, .01))
            raise TimeoutError()
        delay = origin + captured / fps - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        stamp = clock_stamp()
        captured += 1
        mosaic[:64, :64] = captured % 256
        info = dict(sdk_frame_number=captured, width=w, height=h, pixel_type=2,
                    host_receive_perf_counter_ns=stamp['host_perf_counter_ns'],
                    host_receive_monotonic_ns=stamp['host_monotonic_ns'], host_utc_ns=stamp['host_utc_ns'],
                    timestamp_source='host_receive_perf_counter')
        frame = RawFrame(ctypes.string_at(mosaic.ctypes.data, mosaic.nbytes), info, w, h)
        journal.observe_capture(info)
        return frame

    with tempfile.TemporaryDirectory(prefix='offline-avi-', dir=args.source.parent) as temp:
        video = Path(temp) / 'benchmark.avi'
        writer = _MjpegAvi(video, (w, h), fps, pixels)
        writer.open()
        journal = RecordingJournal(video, fps)
        pump = RecordingPump(grab, writer.write, journal, 128 * 1024**2, 8, prepare=writer.compress)
        origin = time.perf_counter()
        pump.start()
        try:
            while not done.is_set():
                try:
                    preview = pump.preview(.2)
                except TimeoutError:
                    continue
                image = convert_mvs_buffer(w, h, 2, preview.pixels, pixels)
                cv2.resize(image, (640, 426), interpolation=cv2.INTER_AREA)
        finally:
            error = pump.finish()
            writer.close()
            journal.close(error)
        report = inspect_recording(video)
        print(json.dumps(dict(outcome=report['outcome'], capture=report.get('capture',{}),
              counts=report.get('counts'), local_drops=report.get('local_drops_by_reason'),
              max_saved_gap=report.get('saved',{}).get('max_receive_gap_s'),
              file_MB=round(video.stat().st_size/1e6, 1),
              integrity_errors=report['integrity_errors'], failures=report['acceptance_failures'])))
        return int(report['outcome'] != 'pass' or report['counts']['decoded'] != count)


if __name__ == '__main__':
    raise SystemExit(main())
