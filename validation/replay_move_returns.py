"""Rerun G4 on original buffers at the recorded GUI return cadence (not a live test)."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import time
from types import SimpleNamespace

import cv2

from controllers.reservoir_vision import ReservoirVisionMixin
from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.reservoir_watch import PickedSeed
from validation.replay_picked_pair import read


def run(video,out,last):
    meta=json.loads(video.with_suffix('.vision-session.json').read_text(encoding='utf8'))
    seeds={s['name']:PickedSeed(s['name'],tuple(s['point']),s['pitch'],tuple(s['bounds']))
           for s in meta['picked_pixel_seeds']}
    when=defaultdict(dict)
    for r in read(Path(meta['detection_directory'])/'returns.csv'):
        when[(r['capture_epoch'],r['sdk_frame_number'],r['host_receive_perf_counter_ns'])][r['region_id']]=r['fresh']=='True'
    app=SimpleNamespace(_outlet_seeds=seeds,_recording_vision=None,_mix_pair=(),_mix_target=None)
    ReservoirVisionMixin._arm_outlet_tracks(app)
    out.mkdir(parents=True,exist_ok=False)
    model=NativeTileG4Predictor('models/g4_unet',batch_size=1)
    d=PriorityVisionDetector(lambda:model,out/'worker',app._vision_pixel_regions,inspection_enabled=False,
                             same_frame_groups=True,max_task_age_s=10,clock_policy='replay')
    cap=cv2.VideoCapture(str(video));trace=[]
    try:
        for i,s in enumerate(read(video.with_suffix('.timestamps.csv'))):
            if i>last:break
            ok,image=cap.read()
            if not ok or int(s['video_frame_index'])!=i:raise RuntimeError('original AVI correspondence failed')
            ep,sdk,ns=(s[k] for k in ('capture_epoch','sdk_frame_number','host_receive_perf_counter_ns'))
            returned=when.get((ep,sdk,ns),{})
            if returned.keys()!=seeds.keys():continue
            image.flags.writeable=False
            p=FramePacket(video.name,i,float(s['receive_relative_s']),'recorded',image,FrameTiming(
                int(sdk),receive_perf_counter_ns=int(ns),clock_domain='recorded',capture_epoch=int(ep)))
            if list(d.regions.values())!=app._vision_pixel_regions:d.update_regions(app._vision_pixel_regions)
            if not d.submit(p):raise RuntimeError('frame rejected: '+sdk)
            deadline=time.monotonic()+12
            while not (group:=d.poll_group()):
                if d.error or time.monotonic()>deadline:raise RuntimeError(d.error or 'no inference result')
                time.sleep(.001)
            ReservoirVisionMixin._follow_outlets(app,group,all(returned.values()) and all(r.data_valid for r in group),d)
            trace.append(dict(avi=i,sdk=int(sdk),states={k:t.state for k,t in app._outlet_tracks.items()},
                        observed={k:t.accepted[0]['centroid_px'] if t.accepted else None for k,t in app._outlet_tracks.items()}))
    finally:
        cap.release();d.finish();d.worker.join()
    if d.error:raise RuntimeError(d.error)
    report=dict(video=str(video),scope='offline G4; original GUI return cadence; no camera or AM',
                last_frame_requested=last,weight_hash=model.manifest['weights_sha256'],trace=trace)
    (out/'review.json').write_text(json.dumps(report,indent=2),encoding='utf8')
    print(len(trace),'groups;',json.dumps([r for r in trace if 199<=r['avi']<=211]))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video',type=Path);parser.add_argument('output',type=Path)
    parser.add_argument('--last',type=int,required=True)
    args=parser.parse_args();run(args.video,args.output,args.last)
