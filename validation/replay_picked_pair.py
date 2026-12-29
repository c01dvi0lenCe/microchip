"""Run the application's G4 region worker and pair state machine on every original AVI frame.

The independent bystander audit is never submitted to the worker. Replay is not a live rate test.
"""
import argparse
import csv
import json
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from controllers.reservoir_vision import ReservoirVisionMixin
from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.reservoir_watch import PickedSeed, overlap


def read(path):
    with path.open(encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))


def witness(image,box):
    x,y,w,h=box
    crop=image[y:y+h,x:x+w]
    mask=np.uint8((crop[:,:,2]<50)&(crop[:,:,0]>crop[:,:,2]))
    _,_,stats,_=cv2.connectedComponentsWithStats(mask)
    hits=[(x+a,y+b,c,d) for a,b,c,d,size in stats[1:].tolist()
          if size>3500 and a>0 and b>0 and a+c<w and b+d<h]
    return hits[0] if len(hits)==1 else None


def run(video,spec,out):
    cv2.setNumThreads(2)
    stamps=read(video.with_suffix('.timestamps.csv'))
    if spec['video']!=video.name:raise ValueError('wrong video for first-frame clicks')
    cap=cv2.VideoCapture(str(video));assert cap.isOpened()
    h,w=(int(cap.get(p)) for p in (cv2.CAP_PROP_FRAME_HEIGHT,cv2.CAP_PROP_FRAME_WIDTH))
    seeds={k:PickedSeed(k,tuple(pt),spec['pitch_px'],(0,0,w,h)) for k,pt in spec['points'].items()}
    app=SimpleNamespace(_outlet_seeds=seeds,_recording_vision=None,_mix_pair=tuple(sorted(seeds)),
                        _mix_target=tuple(spec['target']))
    ReservoirVisionMixin._arm_outlet_tracks(app)
    if overlap(*(r.roi for r in app._vision_pixel_regions)):raise ValueError('initial windows overlap')
    out.mkdir(parents=True,exist_ok=False)
    (out/'setup.json').write_text(json.dumps(spec,indent=2))
    model=NativeTileG4Predictor('models/g4_unet',batch_size=1)
    model.predict_batch([np.full((512,512,3),255,np.uint8)])
    det=PriorityVisionDetector(lambda:model,out/'worker',app._vision_pixel_regions,same_frame_groups=True,
            inspection_enabled=False,task_period_s=.001,max_task_age_s=10,clock_policy='replay')
    rows=[];shots={};last_regions=tuple(app._vision_pixel_regions)
    try:
        for i,s in enumerate(stamps):
            ok,im=cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1 or int(s['video_frame_index'])!=i:
                raise ValueError('source alignment failed')
            sdk=int(s['sdk_frame_number'])
            im.flags.writeable=False
            p=FramePacket(video.name,i,float(s['receive_relative_s']),'recorded_receive',im,
                FrameTiming(sdk,receive_perf_counter_ns=int(s['host_receive_perf_counter_ns']),
                            capture_epoch=int(s['capture_epoch']),clock_domain='recorded_host'))
            regions=tuple(app._vision_pixel_regions)
            if regions!=last_regions:
                assert det.update_regions(regions);last_regions=regions
            start=time.perf_counter();assert det.submit(p)
            while not (group:=det.poll_group()):
                if det.error or time.perf_counter()-start>12:raise RuntimeError(det.error or 'incomplete group')
                time.sleep(.001)
            cost=(time.perf_counter()-start)*1000
            assert all(r.packet is p and r.data_valid for r in group)
            was_joint=app._mix_window is not None
            ReservoirVisionMixin._follow_outlets(app,group,True,det)
            joint=app._mix_window
            switch=not was_joint and joint is not None
            accepted=[part for _,parts in app._task_display_parts.values() for part in parts]
            other=witness(im,spec['bystander_audit_only'])
            inc=None if other is None else any(overlap(other,r.roi) for r in regions)
            state=joint.state if was_joint else '+'.join(t.state for t in app._outlet_tracks.values())
            switch_target=[t.center for t in app._outlet_tracks.values()] if switch else None
            row=dict(avi=i,sdk=sdk,seconds=p.timestamp_s,phase='joint' if was_joint else 'separate',
                     regions=[r.roi for r in regions],state=state,switch=switch,switch_centers=switch_target,
                     task_xy=[a['centroid_px'] for a in accepted],task_areas=[a['area_px'] for a in accepted],
                     ignored_slivers=joint.ignored_slivers if was_joint else 0,witness_box=other,
                     witness_intersects=inc,return_ms=cost)
            rows.append(row)
            if switch or i in (0,10,209,210,220,len(stamps)-1):
                x,y,r,b=spec['review_crop_xyxy'];img=im[y:b,x:r].copy()
                for result in group:
                    a,b0,w0,h0=result.roi
                    cv2.rectangle(img,(a-x,b0-y),(a+w0-x-1,b0+h0-y-1),(200,145,45),2)
                    boxes={tuple(q['bbox_xywh']) for q in app._task_display_parts.get(result.region_id,(None,()))[1]}
                    contours,_=cv2.findContours(result.mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE,offset=(a,b0))
                    for c in contours:
                        if cv2.boundingRect(c) in boxes:cv2.drawContours(img,[c],-1,(45,220,76),3,offset=(-x,-y))
                tile=cv2.resize(img,(240,330),interpolation=cv2.INTER_AREA)
                foot=np.full((32,240,3),250,np.uint8)
                cv2.putText(foot,f'F{i} | {row["phase"]}',(6,22),0,.57,(30,30,30),1,cv2.LINE_AA)
                shots[i]=np.vstack((tile,foot))
            if i%150==0:print(i,state,flush=True)
            if not was_joint and not switch and any(t.state in ('conflict','ambiguous','lost') for t in app._outlet_tracks.values()):
                print('tracking stopped:',row,flush=True);break
    finally:
        cap.release();det.finish();det.worker.join()
    if det.error or det.log.error:raise RuntimeError(det.error or det.log.error)
    with (out/'frames.csv').open('x',encoding='utf-8-sig',newline='') as f:
        wr=csv.DictWriter(f,fieldnames=list(rows[0]));wr.writeheader();wr.writerows(rows)
    events=read(out/'worker'/'events.csv')
    outcome=dict(frames=len(rows),original_frames=len(stamps),weight_hash=model.manifest['weights_sha256'],
                 switches=[r['avi'] for r in rows if r['switch']],states=dict(Counter(r['state'] for r in rows)),
                 first_single=next((r['avi'] for r in rows if r['state']=='one_contour'),None),
                 third_located=sum(r['witness_box'] is not None for r in rows),
                 third_intersects=sum(r['witness_intersects'] is True for r in rows),
                 frames_rejecting_slivers=sum(r['ignored_slivers']>0 for r in rows),
                 frame210=next((r for r in rows if r['avi']==210),None),
                 verified_mix_events=sum(json.loads(e['detail']).get('verified_mixing') is True for e in events if e['event']=='mix_observation'),
                 journal_mix_observations=sum(e['event']=='mix_observation' for e in events),
                 scope='sequential read-only dynamic-ROI replay, not camera/encoder/GUI latency; no chemical mixedness measurement')
    (out/'summary.json').write_text(json.dumps(outcome,indent=2))
    cv2.imencode('.png',cv2.hconcat([shots[i] for i in sorted(shots)]))[1].tofile(out/'keyframes.png')
    print(json.dumps(outcome),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ('video','setup','output'):p.add_argument(arg,type=Path)
    a=p.parse_args();run(a.video,json.loads(a.setup.read_text(encoding='utf8')),a.output)
