"""Offline acceptance of the daily automatic preview, using AVI pixels, not saved ROIs."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import time

import cv2
import numpy as np

from dmf.vision.auto_detector import AutoMoveDetector
from dmf.vision.contracts import FramePacket,FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor


def run(video,out):
    out.mkdir(parents=True,exist_ok=False)
    cv2.setNumThreads(2)
    with video.with_suffix('.timestamps.csv').open(encoding='utf-8-sig') as handle:
        stamps=list(csv.DictReader(handle))
    cap=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
    d=AutoMoveDetector(lambda:NativeTileG4Predictor('models/g4_unet'),out/'worker',
                       save_masks=False,clock_policy='replay',max_task_age_s=15)
    trace=[];shots=[];reasons=Counter()
    try:
        for i,row in enumerate(stamps):
            ok,im=cap.read()
            if not ok or int(row['video_frame_index'])!=i:raise RuntimeError('unaligned input')
            im.flags.writeable=False;sdk=int(row['sdk_frame_number']);epoch=int(row['capture_epoch'])
            p=FramePacket(video.name,i,float(row['receive_relative_s']),'recorded',im,
                FrameTiming(sdk,receive_perf_counter_ns=int(row['host_receive_perf_counter_ns']),
                            clock_domain='recorded',capture_epoch=epoch))
            if not d.submit(p):raise RuntimeError('packet rejected')
            limit=time.monotonic()+90
            while d.processed_generation<d.generation:
                if d.error or time.monotonic()>limit:raise RuntimeError(d.error or 'no worker progress')
                time.sleep(.001)
            view=d.poll_view();states={};xy={}
            if view:
                group,states=view
                assert all(r.packet is p for r in group)
                xy={r.region_id:list(r.components[0]['centroid_px']) for r in group if r.components}
            tentative={r.region_id:list(r.preview_candidate['centroid_px'])
                       for r in view[0] if r.preview_candidate} if view else {}
            trace.append(dict(avi=i,sdk=sdk,states=states,observed=xy,tentative=tentative,status=d.auto_status))
            reasons.update(states.values())
            if i in (0,5,len(stamps)//3,210,2*len(stamps)//3,len(stamps)-1):
                x,y,w,h=d.footprint.roi if d.footprint else (0,0,im.shape[1],im.shape[0])
                scale=600/max(w,h)
                img=cv2.resize(im[y:y+h,x:x+w],None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA)
                sx,sy=img.shape[1]/w,img.shape[0]/h
                if d.footprint:
                    pts=np.int32((np.array(d.footprint.corners)-[x,y])*[sx,sy])
                    cv2.polylines(img,[pts],True,(130,200,230),1)
                for k,(u,v) in (xy|tentative).items():
                    pt=round((u-x)*sx),round((v-y)*sy)
                    cv2.circle(img,pt,10,(60,220,80),1,cv2.LINE_AA)
                    label=k if states[k]=='following' else '?'
                    cv2.putText(img,label,(pt[0]+11,pt[1]-3),0,.52,(245,245,245),1,cv2.LINE_AA)
                cv2.putText(img,f'AVI {i} | {len(xy)} observed',(10,28),0,.7,(0,0,0),3,cv2.LINE_AA)
                cv2.putText(img,f'AVI {i} | {len(xy)} observed',(10,28),0,.7,(255,255,255),1,cv2.LINE_AA)
                shots.append(cv2.copyMakeBorder(img,0,600-img.shape[0],0,600-img.shape[1],cv2.BORDER_CONSTANT))
        if cap.read()[0]:raise ValueError('frames beyond timing journal')
    finally:cap.release();d.finish();d.worker.join()
    if d.error:raise RuntimeError(d.error)
    report=dict(source=str(video),decoded=len(trace),scope='offline ordered G4 replay, not live latency',
                control_output=False,manual_inputs=0,field=vars(d.footprint) if d.footprint else None,
                whole_field_searches=d.searches,local_searches=d.local_searches,
                tracked_frames=dict(Counter(k for r in trace for k in r['observed'])),
                named_drops_per_frame=dict(Counter(sum(s=='following' for s in r['states'].values()) for r in trace)),
                group_frames=sum(bool(r['states']) for r in trace),states=reasons,
                frame210=trace[210] if len(trace)>210 else None,final=trace[-1])
    (out/'frames.json').write_text(json.dumps(trace,ensure_ascii=False),encoding='utf8')
    (out/'review.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
    if len(shots)==6:cv2.imencode('.jpg',np.vstack([np.hstack(shots[i:i+2]) for i in (0,2,4)]))[1].tofile(out/'frames.jpg')
    print(json.dumps(report,ensure_ascii=True))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video',type=Path);parser.add_argument('output',type=Path)
    args=parser.parse_args();run(args.video,args.output)
