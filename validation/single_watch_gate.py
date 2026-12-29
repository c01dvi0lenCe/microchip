"""Camera-only stage 1. No serial, simulated arrival, or control commands."""
import argparse
import csv
import ctypes
from datetime import datetime
import hashlib
import json
from pathlib import Path
import time
from threading import Event, Thread

import cv2
import numpy as np

from dmf.experiment.camera_config import load_camera_config
from dmf.experiment.sources import LiveSource, camera_backend
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.task_regions import TaskRegion, SINGLE_TASK_PERIOD_S
from scripts.check_recording_continuity import inspect_recording, MAX_GAP_NS, MIN_SPAN_NS, MIN_FRAMES


def windows(rows, adjacent_sdk):
    run = []
    longest = ends = 0
    independent=used=0
    first = None
    for row in rows:
        if not row['eligible']:
            run.clear();used=0
            continue
        if run:
            gap = row['ns'] - run[-1]['ns']
            delta = row['sdk'] - run[-1]['sdk']
            if (row['epoch']!=run[-1]['epoch'] or not 0 < gap <= MAX_GAP_NS or delta <= 0
                    or (adjacent_sdk and (delta!=1 or row['avi']!=run[-1]['avi']+1))):
                run.clear();used=0
        run.append(row)
        longest = max(longest,len(run))
        if len(run)-used>=MIN_FRAMES and run[-1]['ns']-run[used]['ns']>=MIN_SPAN_NS:
            independent+=1;used=len(run)
        if len(run)>=MIN_FRAMES and run[-1]['ns']-run[0]['ns']>=MIN_SPAN_NS:
            ends += 1
            if first is None:
                first = dict(avi_indices=[r['avi'] for r in run],
                             span_s=(run[-1]['ns']-run[0]['ns'])/1e9,
                             max_return_age_ms=max(r['return_age_ms'] for r in run))
    return dict(longest_run=longest,eligible_ends=ends,disjoint_windows=independent,first=first)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--usb-counters',action='store_true',help='read-only periodic MVS USB diagnostics')
    parser.add_argument('--gui',action='store_true',help='exercise actual operator preview/record and time results at Tk receipt')
    parser.add_argument('--roi',nargs=4,type=int,metavar=('X','Y','W','H'),default=(1056,768,256,256))
    args = parser.parse_args()
    cv2.setNumThreads(2)  # same per-operation budget as the operator entry
    out = Path('results/validation')/datetime.now().strftime('single_watch_%Y%m%d_%H%M%S_%f')
    out.mkdir(parents=True)
    avi = out/'no_chip.avi'
    roi = TaskRegion('watch1',tuple(args.roi))
    if args.gui:
        if args.usb_counters:parser.error('--usb-counters is available only for the module test')
        from .single_watch_gui import record_gui
        roi,directory,returned,model_device,error=record_gui(out,avi,roi)
        return audit(out,avi,roi,directory,returned,model_device,error,[],'Tk operator; camera only, no serial, no arrival evaluation')
    model = NativeTileG4Predictor('models/g4_unet',batch_size=1)
    model.predict_batch([np.full((512,512,3),255,np.uint8)])
    detector = PriorityVisionDetector(lambda:model,out/'detection',[roi],
        inspection_enabled=False,clock_policy='live',task_period_s=SINGLE_TASK_PERIOD_S,max_task_age_s=.25)
    source = None
    recording = False
    returned = {}
    halt = Event()

    def receive():
        while True:
            result = detector.poll_result()
            if result is not None:
                packet = result.packet
                key = (*packet.capture_key,packet.timing.receive_perf_counter_ns)
                returned[key] = time.perf_counter_ns()
            elif halt.wait(.002):
                break

    listener = Thread(target=receive,daemon=True)
    listener.start()
    samples = []
    config = load_camera_config()['source']

    def instrumented_camera():
        cam = camera_backend(config)
        grab = cam._grab_raw

        def measured(timeout,journal=None):
            frame = grab(timeout,journal)
            ns = frame.metadata['host_receive_perf_counter_ns']
            if journal is not None and (not samples or ns-samples[-1]['ns']>=1_000_000_000):
                sample = dict(ns=ns,sdk=frame.metadata['sdk_frame_number'])
                try:
                    usb = cam.headers.MV_MATCH_INFO_USB_DETECT()
                    query = cam.headers.MV_ALL_MATCH_INFO()
                    query.nType = cam.params.MV_MATCH_TYPE_USB_DETECT
                    query.pInfo = ctypes.addressof(usb)
                    query.nInfoSize = ctypes.sizeof(usb)
                    code = cam.camera.MV_CC_GetAllMatchInfo(query)
                    sample['return_code'] = int(code)&0xffffffff
                    if code==0:
                        sample.update(received=usb.nReceivedFrameCount,errors=usb.nErrorFrameCount,
                                      received_bytes=usb.nReceiveDataSize)
                except Exception as exc:
                    sample['counter_error'] = str(exc)
                samples.append(sample)
            return frame

        cam._grab_raw = measured
        return cam

    try:
        source = LiveSource(config,factory=instrumented_camera if args.usb_counters else None)
        for _ in range(12):
            detector.submit(next(source))
        avi = Path(source.submit_camera_command('start_recording',avi).result(15))
        recording = True
        print('Recording:',str(avi),flush=True)
        end = time.monotonic()+32
        while time.monotonic()<end:
            try:
                packet = next(source)
            except TimeoutError:
                continue
            detector.submit(packet)
    finally:
        detector.finish()
        try:
            if recording:
                source.submit_camera_command('stop_recording').result(60)
        finally:
            if source is not None:
                source.close()
                source.worker.join(15)
            detector.worker.join(30)
            halt.set()
            listener.join()
    return audit(out,avi,roi,out/'detection',returned,model.device,detector.error,samples,
                 'camera modules; no chip task, no Tk, no serial, no arrival evaluation')


def audit(out,avi,roi,directory,returned,model_device,error,samples,scope):
    print('Checking AVI and timed task results',flush=True)
    recording_report = inspect_recording(avi)
    with avi.with_suffix('.timestamps.csv').open(encoding='utf-8') as f:
        lookup = {(int(r['capture_epoch']),int(r['sdk_frame_number']),int(r['host_receive_perf_counter_ns'])):
                  int(r['video_frame_index']) for r in csv.DictReader(f)}
    epochs = {k[0] for k in lookup}
    rows = []
    with (directory/'regions.csv').open(encoding='utf-8') as f:
        for r in csv.DictReader(f):
            key = int(r['capture_epoch']),int(r['capture_identity']),int(r['host_receive_perf_counter_ns'])
            if key[0] not in epochs or r['region_id']!=roi.region_id:
                continue
            ack = returned.get(key)
            age = (ack-key[2])/1e6 if ack is not None else None
            mask_ok = False
            if r['mask_path']:
                mask = cv2.imdecode(np.fromfile(directory/r['mask_path'],np.uint8),cv2.IMREAD_GRAYSCALE)
                mask_ok = (mask is not None and mask.shape==roi.roi[2:][::-1] and
                           hashlib.sha256(mask.tobytes()).hexdigest()==r['mask_pixels_sha256'])
            rows.append(dict(epoch=key[0],sdk=key[1],ns=key[2],avi=lookup.get(key),
                        return_ns=ack,return_age_ms=age,mask=r['mask_path'],mask_verified=mask_ok,
                        reason=r['reason'],eligible=key in lookup and mask_ok and r['data_valid']=='True'
                        and age is not None and 0<=age<=250))
    if rows:
        with (out/'task_returns.csv').open('x',encoding='utf-8',newline='') as f:
            writer = csv.DictWriter(f,fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    task = windows(rows,False)
    strict = windows(rows,True)
    manifest=json.loads((directory/'manifest.json').read_text(encoding='utf8'))
    ages=[r['return_age_ms'] for r in rows if r['return_age_ms'] is not None]
    masks=[r for r in rows if r['mask']]
    aligned=sum(r['mask_verified'] and r['avi'] is not None for r in masks)
    scan_off=manifest.get('inspection_enabled') is False and manifest.get('scan_completed')==0
    report = dict(scope=scope,detection_directory=str(directory.resolve()),
        roi=roi.roi,inspection_enabled=manifest.get('inspection_enabled'),scan_completed=manifest.get('scan_completed'),
        model_backend=model_device,task_period_s=manifest['task_period_s'],
        return_age_p95_ms=float(np.percentile(ages,95)) if ages else None,
        returned_over_250ms=sum(age>250 for age in ages),not_returned=len(rows)-len(ages),
        saved_masks=len(masks),stale_at_detector=sum('stale' in r['reason'] for r in rows),
        max_return_age_ms=250,min_observation_span_s=.25,min_frames=5,max_adjacent_gap_ms=180,
        recording=recording_report,usb_samples=samples,task_attempts=len(rows),matched_masks=aligned,
        fresh_returned=sum(r['eligible'] for r in rows),task_windows=task,adjacent_sdk_windows=strict,
        detector_error=error,gate_pass=(recording_report['outcome']=='pass' and
            strict['disjoint_windows']>=2 and scan_off and aligned==len(masks) and not error))
    (out/'gate.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k not in ('recording','usb_samples')}),flush=True)
    print('AVI:',recording_report['outcome'],recording_report.get('counts'),flush=True)
    print('验收报告:',(out/'gate.json').resolve(),flush=True)
    return int(not report['gate_pass'])


if __name__=='__main__':
    raise SystemExit(main())
