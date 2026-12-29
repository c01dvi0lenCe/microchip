"""Source-paced replay of a nominated pair; no camera, video encoder or AM output."""
import argparse
import json
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from controllers.dual_vision_display import DualVisionDisplayMixin
from controllers.reservoir_vision import ReservoirVisionMixin
from dmf.vision.contracts import FramePacket,FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.reservoir_watch import PickedSeed
from dmf.vision.whole_chip_geometry import plan_tiles,TILE_SIZE
from validation.replay_picked_pair import read


class Viewer(DualVisionDisplayMixin,ReservoirVisionMixin):
    pass


def run(video,spec,out):
    if video.name!=spec['video']:raise ValueError('unexpected recording')
    cv2.setNumThreads(2);stamps=read(video.with_suffix('.timestamps.csv'))
    # Fixed envelope of the initial points + intended destination, including ample native tile context.
    coords=[*spec['points'].values(),spec['target']]
    x0,y0=[max(0,min(axis)-650) for axis in zip(*coords)]
    x1,y1=[max(axis)+850 for axis in zip(*coords)]
    cap=cv2.VideoCapture(str(video))
    if not cap.isOpened():raise ValueError('cannot open original')
    x1=min(x1,int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)));y1=min(y1,int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
    shape=(y1-y0,x1-x0,3);size=int(np.prod(shape));out.mkdir(parents=True,exist_ok=False)
    local=lambda xy:(xy[0]-x0,xy[1]-y0)
    app=Viewer();app._recording_vision=None;app._mix_target=local(spec['target'])
    app._outlet_seeds={k:PickedSeed(k,local(pt),spec['pitch_px'],(0,0,shape[1],shape[0])) for k,pt in spec['points'].items()}
    app._mix_pair=tuple(sorted(app._outlet_seeds));app._arm_outlet_tracks()
    app._watch_run=None;app._window_ready=False;app._vision_last_regions=tuple(app._vision_pixel_regions)
    app.vision_mode_var=SimpleNamespace(get=lambda:'储液池跟随');app.vision_view_var=SimpleNamespace(get=lambda:'原图')
    app.vision_status_var=SimpleNamespace(set=lambda message:None)
    with tempfile.TemporaryFile(dir=out) as cache:
        try:
            for i,s in enumerate(stamps):
                ok,img=cap.read()
                if not ok or int(s['video_frame_index'])!=i or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1:raise ValueError('bad original frame')
                cache.write(np.ascontiguousarray(img[y0:y1,x0:x1]))
        finally:cap.release()
        cache.seek(0);print('lossless replay cache ready',flush=True)
        model=NativeTileG4Predictor('models/g4_unet',batch_size=1)
        model.predict_batch([np.full((512,512,3),255,np.uint8)])
        d=PriorityVisionDetector(lambda:model,out/'worker',app._vision_last_regions,inspection_enabled=False,
                same_frame_groups=True,task_period_s=.001,max_task_age_s=.25,clock_policy='live')
        history=[];jitter=[]
        def check_halos():
            for r in app._vision_pixel_regions:
                for t in plan_tiles(shape,r.roi):
                    if not (0<=t.input_x<=shape[1]-TILE_SIZE and 0<=t.input_y<=shape[0]-TILE_SIZE):
                        raise ValueError('native context would differ from full AVI')
        def poll():
            g=d.poll_group()
            if not g:return
            app._accept_same_frame_group(g,d)
            p=g[0].packet
            history.append(dict(avi=p.frame_id,sdk=p.capture_identity,age=app._same_frame_return_ms,
                                timely=app._vision_latest_result is not None,regions=[r.region_id for r in g],
                                epochs=[r.epoch for r in g],source_s=p.timestamp_s,
                                state=app._outlet_status(),timing_window=app._window_ready))
            regs=tuple(app._vision_pixel_regions)
            if regs!=app._vision_last_regions:
                check_halos();d.update_regions(regs);app._vision_last_regions=regs
                app._watch_run=None;app._window_ready=False
        try:
            check_halos()
            base=time.perf_counter_ns()+150_000_000;mono=time.monotonic_ns()+150_000_000
            zero=int(stamps[0]['host_receive_perf_counter_ns']);next_poll=0
            for i,s in enumerate(stamps):
                image=np.frombuffer(cache.read(size),np.uint8).reshape(shape)
                # submit() may share a source image only when it has an independent immutable owner.
                im=np.array(image,copy=True);im.flags.writeable=False
                delay=int(s['host_receive_perf_counter_ns'])-zero;due=base+delay
                while time.perf_counter_ns()<due:
                    if time.perf_counter_ns()>=next_poll:poll();next_poll=time.perf_counter_ns()+8_000_000
                    time.sleep(.001)
                p=FramePacket('paced-avi',i,delay/1e9,'paced_receive',im,
                    FrameTiming(int(s['sdk_frame_number']),mono+delay,due,clock_domain='host_monotonic',
                                capture_epoch=int(s['capture_epoch'])))
                jitter.append((time.perf_counter_ns()-due)/1e6);app._latest_camera_packet=p
                if not d.submit(p):raise RuntimeError(d.error or 'submission rejected')
                poll()
            until=time.monotonic()+.5
            while time.monotonic()<until:poll();time.sleep(.008)
        finally:d.finish();d.worker.join()
        if d.error or d.log.error:raise RuntimeError(d.error or d.log.error)
    events=read(out/'worker'/'events.csv')
    usable=[r for r in history if r['timely']]
    outcome=dict(scope='source-paced lossless native pixel replay; no SDK/encoder/Tk painting',
                 source_total=len(stamps),group_returns=len(history),timely_groups=len(usable),
                 source_publish_jitter_p95_ms=float(np.percentile(jitter,95)),
                 return_p95_ms=float(np.percentile([r['age'] for r in history],95)) if history else None,
                 longest_timely_run=0,disjoint_timing_windows=0,
                 switch_frames=[int(e['capture_identity']) for e in events if e['event']=='mix_window_open'],
                 frame210=next((r for r in history if r['avi']==210),None),
                 states=dict(Counter(r['state'] for r in usable)),scan_completed=d.scan_completed,
                 false_mixing_outputs=sum(json.loads(e['detail']).get('verified_mixing') is True for e in events if e['event']=='mix_observation'))
    phase_stats={}
    for name,n in [('separate',2),('joint',1)]:
        members=[r for r in history if len(r['regions'])==n]
        prev=None;count=unused=longest=windows=0
        for r in members:
            if not r['timely']:prev=None;count=unused=0;continue
            if (not prev or prev['sdk']+1!=r['sdk'] or prev['epochs']!=r['epochs']
                    or not 0<r['source_s']-prev['source_s']<=.18):count=unused=0
            if not unused:start=r['source_s']
            count+=1;unused+=1;longest=max(longest,count)
            if unused>=5 and r['source_s']-start>=.25:windows+=1;unused=0
            prev=r
        phase_stats[name]=dict(returned=len(members),timely=sum(r['timely'] for r in members),
            longest=longest,disjoint_timing_windows=windows)
    outcome['phases']=phase_stats
    outcome['longest_timely_run']=max(p['longest'] for p in phase_stats.values())
    outcome['disjoint_timing_windows']=sum(p['disjoint_timing_windows'] for p in phase_stats.values())
    (out/'summary.json').write_text(json.dumps(outcome,ensure_ascii=False,indent=2),encoding='utf8')
    (out/'returns.json').write_text(json.dumps(history,ensure_ascii=False),encoding='utf8')
    print(json.dumps(outcome),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for k in ('video','setup','output'):p.add_argument(k,type=Path)
    a=p.parse_args();run(a.video,json.loads(a.setup.read_text(encoding='utf8')),a.output)
