"""Camera-only acceptance capture: never imports or opens serial control."""
import argparse
import csv
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import sys
import time

import cv2

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dmf.experiment.camera_config import load_camera_config
from dmf.experiment.sources import LiveSource
from dmf.vision.image_io import write_image


def check_camera(config_path, output, duration_s=10., record=False, source_factory=LiveSource):
    if not 0 < duration_s <= 3600:
        raise ValueError('duration_s must be in (0, 3600]')
    config = load_camera_config(config_path)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    report = dict(status='error', serial_opened=False, control_output=False,
                  model_required=False, exposure_time_verified=False, frames=0,
                  errors=[], warnings=[], recording_path=None, photo_path=None)
    source = None
    last = None
    stamps = []
    gaps = 0
    previous_id = None
    recording_started = False
    recording_start_requested = False
    started = time.perf_counter()
    try:
        source = source_factory(config['source'])
        fields = ('frame_id', 'timestamp_s', 'timestamp_source', 'capture_frame_id',
                  'receive_monotonic_ns', 'receive_perf_counter_ns', 'device_timestamp_raw',
                  'width', 'height', 'queue_overwrites')
        with (output / 'frames.csv').open('w', encoding='utf-8', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            # The first valid image, not SDK initialization, starts the capture interval.
            deadline = None
            startup_deadline = started + source.startup_timeout
            while deadline is None or time.perf_counter() < deadline:
                try:
                    packet = next(source)
                except TimeoutError:
                    if not source.worker.is_alive():
                        raise RuntimeError('camera capture worker ended without a frame')
                    if deadline is None and time.perf_counter() >= startup_deadline:
                        raise TimeoutError('camera did not deliver its first frame before startup timeout')
                    continue
                last = packet
                if deadline is None:
                    deadline = time.perf_counter() + duration_s
                    if record:
                        recording_start_requested = True
                        report['recording_path'] = source.submit_camera_command(
                            'start_recording', output / 'capture.avi').result(timeout=15)
                        recording_started = True
                timing = asdict(packet.timing) if packet.timing else {}
                current_id = timing.get('capture_frame_id')
                if current_id is not None and previous_id is not None and current_id > previous_id:
                    gaps += max(0, current_id - previous_id - 1)
                previous_id = current_id
                stamp = timing.get('receive_perf_counter_ns')
                if stamp is not None:
                    stamps.append(stamp)
                writer.writerow(dict(frame_id=packet.frame_id, timestamp_s=packet.timestamp_s,
                    timestamp_source=packet.timestamp_source,
                    width=packet.image_bgr.shape[1], height=packet.image_bgr.shape[0],
                    **{key: timing.get(key) for key in fields[3:7]},
                    queue_overwrites=timing.get('queue_overwrites')))
                report['frames'] += 1
        if recording_started:
            source.submit_camera_command('stop_recording').result(timeout=15)
            recording_started = False
            recording_start_requested = False
        if last is None:
            raise RuntimeError('no camera frames received')
        path = output / 'last_frame.png'
        if not write_image(path, last.image_bgr):
            raise OSError('photo write failed')
        report['photo_path'] = str(path.resolve())
        # Sparse native sampling diagnoses darkness; it is not a segmentation Q gate.
        gray = cv2.cvtColor(last.image_bgr[::8, ::8], cv2.COLOR_BGR2GRAY)
        report['brightness_mean_8bit'] = float(gray.mean())
        report['dark_fraction_below_16'] = float((gray < 16).mean())
        if report['dark_fraction_below_16'] > .95:
            report['warnings'].append('Very dark image: inspect illumination/lens/exposure before analysis')
        report['status'] = 'capture_complete'
    except Exception as exc:
        report['errors'].append(str(exc))
    finally:
        if source is not None:
            if recording_started or recording_start_requested:
                try:
                    source.submit_camera_command('stop_recording').result(timeout=15)
                except Exception as exc:
                    report['errors'].append('recording finalization: ' + str(exc))
            source.close()
            source.worker.join(max(2., source.timeout + 1.))
            report['camera_released'] = not source.worker.is_alive()
            report['camera_settings'] = source.device_snapshot
            report['queue_overwrites'] = source.queue_overwrites
            if source.close_error:
                report['errors'].append(source.close_error)
            if not report['camera_released']:
                report['errors'].append('camera worker is still closing; do not reopen yet')
        else:
            report['camera_released'] = True
        report['delivered_sdk_number_gaps_composite'] = gaps
        report['sdk_capture_skips'] = None
        report['elapsed_wall_s'] = time.perf_counter() - started
        report['delivered_fps'] = ((len(stamps) - 1) * 1e9 / (stamps[-1] - stamps[0])
                                   if len(stamps) > 1 and stamps[-1] > stamps[0] else None)
        report['timestamp_note'] = 'PC buffer receive time, not verified sensor exposure time'
        if report['errors']:
            report['status'] = 'error'
        (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'configs/camera_mvs.yaml')
    parser.add_argument('--seconds', type=float, default=10.)
    parser.add_argument('--record', action='store_true', help='Also validate vendor AVI and timestamp sidecars')
    parser.add_argument('--output', type=Path,
                        default=ROOT / 'results/camera_acceptance' / datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    args = parser.parse_args(argv)
    report = check_camera(args.config, args.output, args.seconds, args.record)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print('Output:', args.output.resolve())
    return 0 if report['status'] == 'capture_complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
