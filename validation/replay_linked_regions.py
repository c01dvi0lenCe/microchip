"""Offline G4 diagnostic: remap saved ROI masks to decoded AVI frames, never drive hardware."""
import argparse
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import time

import cv2
import numpy as np

from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.g4_model import G4UNetPredictor
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.task_regions import TaskRegion


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('avi',type=Path)
    parser.add_argument('--roi',nargs=4,action='append',required=True,type=int)
    parser.add_argument('--frames',type=int,default=48)
    args = parser.parse_args()
    regions = [TaskRegion(f'watch{i}',tuple(roi)) for i,roi in enumerate(args.roi,1)]
    output = Path('results/validation') / datetime.now().strftime('linked_epoch_%Y%m%d_%H%M%S_%f')
    with args.avi.with_suffix('.timestamps.csv').open(encoding='utf-8-sig') as f:
        stamps = list(csv.DictReader(f))
    if not 1 <= args.frames <= len(stamps):
        parser.error('requested frame count outside recording')
    # Older recordings have no epoch column. Label these two simulated acquisition
    # runs here only. Alignment to the original file uses its unmodified ID + clock.
    epoch = int(stamps[0].get('capture_epoch') or 1)
    cap = cv2.VideoCapture(str(args.avi))
    model = G4UNetPredictor('models/g4_unet',batch_size=1)
    model.predict_batch([np.full((512,512,3),255,np.uint8)])
    detector = PriorityVisionDetector(lambda:model,output,regions,clock_policy='replay')
    lookup = {}
    try:
        for i,r in enumerate(stamps[:args.frames]):
            ok,frame = cap.read()
            if not ok or i != int(r['video_frame_index']):
                raise ValueError('missing or mismatched AVI frame')
            ns = int(r['host_receive_perf_counter_ns'])
            ident = int(r['sdk_frame_number'])
            key = (ident,ns)
            if key in lookup:
                raise ValueError('ambiguous source timestamp')
            lookup[key] = i
            if i==0:
                detector.submit(FramePacket('live',0,(ns-1)/1e9,'diagnostic_preview',frame,
                    FrameTiming(675,receive_perf_counter_ns=ns-1,clock_domain='recorded_host',capture_epoch=epoch-1)))
                start = time.perf_counter_ns()
                first = ns
            delay = (start + ns-first - time.perf_counter_ns())/1e9
            if delay>0:
                time.sleep(delay)
            accepted = detector.submit(FramePacket('live',i+1,ns/1e9,'recorded_host_receive',frame,
                FrameTiming(ident,receive_perf_counter_ns=ns,clock_domain='recorded_host',capture_epoch=epoch)))
            if not accepted:
                raise ValueError(f'rejected recording frame {i}: {detector.error}')
    finally:
        detector.finish()
        detector.worker.join()
        cap.release()

    counts = {r.region_id:0 for r in regions}
    with (output/'regions.csv').open(encoding='utf-8') as f, (output/'avi-mask-map.csv').open('x',newline='',encoding='utf-8') as out:
        writer = csv.writer(out)
        writer.writerow(('region','avi_frame_index','sdk_frame_number','host_receive_perf_counter_ns','mask_path','data_valid'))
        for row in csv.DictReader(f):
            if row['region_id'] not in counts or int(row['capture_epoch'])!=epoch or not row['mask_path']:
                continue
            key = int(row['capture_identity']),int(row['host_receive_perf_counter_ns'])
            mask = cv2.imdecode(np.fromfile(output/row['mask_path'],np.uint8),cv2.IMREAD_GRAYSCALE)
            if mask is None or hashlib.sha256(mask.tobytes()).hexdigest()!=row['mask_pixels_sha256']:
                raise ValueError('saved mask missing or changed')
            idx = lookup[key]
            writer.writerow((row['region_id'],idx,*key,row['mask_path'],row['data_valid']))
            counts[row['region_id']] += int(row['data_valid']=='True')
    print(json.dumps(dict(source=str(args.avi),output=str(output),replayed=len(lookup),
        backend=model.device,valid_mapped_masks=counts,failed_tasks_and_scan=detector.failed,
        duplicate_or_old=detector.duplicate_frames,error=detector.error),ensure_ascii=True))
    return int(not all(counts.values()) or bool(detector.error) or detector.duplicate_frames!=0)


if __name__=='__main__':
    raise SystemExit(main())
