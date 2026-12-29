"""Replay real AVI frames through automatic discovery, tracking and partial preview, without hardware."""
import argparse
from collections import Counter
import json
import hashlib
from pathlib import Path
import tempfile
import threading
import time

import cv2
import numpy as np

from dmf.vision.auto_detector import AutoMoveDetector
from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor
from .replay_group_step import read_csv, write_csv


def sampled_avi(video,stamps,path,fps):
    """Rewrap exact MJPEG packets before pacing; avoid decoding skipped full frames."""
    raw=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_FORMAT,-1])
    fourcc=cv2.VideoWriter_fourcc(*'MJPG')
    if not raw.isOpened() or int(raw.get(cv2.CAP_PROP_FOURCC))!=fourcc:
        raw.release();raise ValueError('lossless sampled replay requires MJPEG AVI')
    size=(int(raw.get(cv2.CAP_PROP_FRAME_WIDTH)),int(raw.get(cv2.CAP_PROP_FRAME_HEIGHT)))
    writer=cv2.VideoWriter(str(path),cv2.CAP_FFMPEG,fourcc,fps,size,[cv2.VIDEOWRITER_PROP_RAW_VIDEO,1])
    expected=[];pos=0
    try:
        if not writer.isOpened():raise ValueError('cannot rewrap sampled MJPEG')
        for row in stamps:
            index=int(row['video_frame_index'])
            while pos<index:
                if not raw.grab():raise ValueError('missing compressed source frame')
                pos+=1
            ok,jpeg=raw.read();pos+=1
            if not ok:raise ValueError('missing JPEG')
            writer.write(jpeg);expected.append(hashlib.sha256(jpeg).digest())
    finally:writer.release();raw.release()
    check=cv2.VideoCapture(str(path),cv2.CAP_FFMPEG,[cv2.CAP_PROP_FORMAT,-1])
    try:
        for digest in expected:
            ok,jpeg=check.read()
            if not ok or hashlib.sha256(jpeg).digest()!=digest:raise ValueError('sampled JPEG mismatch')
        if check.read()[0]:raise ValueError('extra JPEG')
    finally:check.release()


def run(video,out,start,count,bench_fps=None,limited_cohorts=False,sample_fps=None,profile_tiles=False,cooperative_survey=False):
    if bench_fps is not None and (not np.isfinite(bench_fps) or bench_fps<=0):raise ValueError('bench_fps must be positive')
    if sample_fps is not None and (bench_fps is not None or not np.isfinite(sample_fps) or sample_fps<=0):
        raise ValueError('select native time sampling OR slowed bench delivery')
    stamps=read_csv(video.with_suffix('.timestamps.csv'))
    if start<0 or count<=0 or start+count>len(stamps):raise ValueError('invalid source interval')
    stamps=stamps[start:start+count];source_count=count
    source_fps=((count-1)/(float(stamps[-1]['receive_relative_s'])-float(stamps[0]['receive_relative_s']))
                if count>1 else None)
    if sample_fps:
        origin=float(stamps[0]['receive_relative_s']);slots={}
        for row in stamps:
            time_index=(float(row['receive_relative_s'])-origin)*sample_fps
            slot=round(time_index);error=abs(time_index-slot)
            if slot not in slots or error<slots[slot][0]:slots[slot]=(error,row)
        stamps=[r for _,r in slots.values()];count=len(stamps)
    cv2.setNumThreads(2)
    model=NativeTileG4Predictor('models/g4_unet')
    model.predict_batch([np.full((512,512,3),255,np.uint8)])
    out.mkdir(parents=True,exist_ok=False)
    scratch=None;input_video=video
    if sample_fps:
        scratch=tempfile.TemporaryDirectory(dir=out)
        input_video=Path(scratch.name)/'sampled.avi'
        sampled_avi(video,stamps,input_video,sample_fps)
    d=AutoMoveDetector(lambda:model,out/'worker',clock_policy='live',save_masks=False,cooperative_survey=cooperative_survey)
    d.profile_tiles=profile_tiles
    if limited_cohorts:
        # Force the production cohort path on this real five/six-drop clip.
        # Replay only: do not imply that the video contains 24 physical droplets.
        d.MAX_REGIONS=4;d.COHORT_SIZE=2
    errors=[];release=[];returns=[];done=threading.Event()
    def feed():
        cap=cv2.VideoCapture(str(input_video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
        try:
            pos=0 if sample_fps else start
            if not cap.set(cv2.CAP_PROP_POS_FRAMES,pos):raise ValueError('seek failed')
            for i,r in enumerate(stamps):
                avi=int(r['video_frame_index']);sdk=int(r['sdk_frame_number'])
                decode_index=i if sample_fps else avi
                while pos<decode_index:
                    if not cap.grab():raise ValueError('missing source frame')
                    pos+=1
                ok,im=cap.read();pos+=1
                if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=decode_index+1:raise ValueError('unaligned AVI')
                t=float(r['receive_relative_s'])
                if i==0:t0=t;wall=time.perf_counter()
                elapsed=t-t0 if bench_fps is None else i/bench_fps
                due=wall+elapsed
                time.sleep(max(0.,due-time.perf_counter()))
                ns=time.perf_counter_ns();mono=time.monotonic_ns()
                im.flags.writeable=False
                packet=FramePacket(video.name,avi,t if bench_fps is None else elapsed,
                    'recorded' if bench_fps is None else 'bench_cadence',im,FrameTiming(sdk,mono,ns,
                    clock_domain='host_monotonic',capture_epoch=int(r['capture_epoch'])))
                if not d.submit(packet):raise RuntimeError(d.error or 'frame rejected')
                release.append(dict(avi=avi,sdk=sdk,t_s=t,host_ns=ns,decoder_lag_ms=max(0,(ns/1e9-due)*1000)))
        except Exception as exc:errors.append(str(exc))
        finally:cap.release();done.set()
    source=threading.Thread(target=feed);source.start()
    last_complete_deadline=0;next_partial=0
    try:
        while True:
            now=time.perf_counter_ns()
            view=d.poll_view()
            if view:
                group,states=view;p=group[0].packet;ns=p.timing.receive_perf_counter_ns
                fresh=(0<=now-ns<=250_000_000 and all(r.data_valid and r.packet is p for r in group))
                if fresh:last_complete_deadline=ns+250_000_000
                returns.append(dict(kind='complete' if group[0].scene_complete else 'cohort',
                    avi=p.frame_id,sdk=p.capture_identity,fresh=fresh,epoch=p.capture_key[0],receive_ns=ns,
                    ids=','.join(sorted(k for k,v in states.items() if v=='following')),
                    priority_ids=','.join(sorted(r.region_id for r in group if r.motion_priority)),
                    age_ms=(now-ns)/1e6,regions=len(group),named=sum(s=='following' for s in states.values()),
                    visible=sum(bool(r.components or r.preview_candidate) for r in group)))
            if now>last_complete_deadline and now>=next_partial:
                group=d.poll_partial_preview()
                if group:
                    p=group[0].packet;ns=p.timing.receive_perf_counter_ns
                    if 0<=now-ns<=250_000_000 and all(r.packet is p and r.data_valid for r in group):
                        next_partial=now+80_000_000;d.note_partial_preview(group)
                        returns.append(dict(kind='partial',avi=p.frame_id,sdk=p.capture_identity,fresh=True,
                            epoch=p.capture_key[0],receive_ns=ns,ids='',priority_ids='',
                            age_ms=(now-ns)/1e6,regions=len(group),named=0,visible=len(group)))
            if done.is_set() and (not release or now-release[-1]['host_ns']>600_000_000):break
            time.sleep(.012)
    finally:
        source.join();d.finish();d.worker.join()
        if scratch:scratch.cleanup()
    if errors or d.error or d.log.error:raise RuntimeError(errors or d.error or d.log.error)
    write_csv(out/'release.csv',release)
    if returns:write_csv(out/'returns.csv',returns)
    complete=[r for r in returns if r['kind']=='complete']
    fresh=[r for r in complete if r['fresh']]
    result=dict(source=str(video),scope='full native AVI; detect from scratch, capture clock starts at decoder '
                'delivery; 12ms polling, no Tk/SDK/encoder. Decoder lag is not camera latency.',
                bench_fps=bench_fps,limited_cohorts=limited_cohorts,sample_fps_on_original_clock=sample_fps,
                source_count=source_count,source_avi_fps=source_fps,
                max_regions=d.MAX_REGIONS,cohort_size=d.COHORT_SIZE,
                avi_start=start,input_count=count,released_fps=(count-1)*1e9/(release[-1]['host_ns']-release[0]['host_ns'])
                if count>1 else None,recorded_fps=(count-1)/(release[-1]['t_s']-release[0]['t_s']) if count>1 else None,
                whole_searches=d.searches,complete=len(complete),timely_complete=len(fresh),
                timely_named_histogram=Counter(r['named'] for r in fresh),
                timely_partial_source_frames=len({r['avi'] for r in returns if r['kind']=='partial'}),
                complete_p95_ms=float(np.percentile([r['age_ms'] for r in complete],95)) if complete else None,
                control_output=False)
    for n in (5,6):
        previous=None;longest=streak=windows=0;window=[]
        for r in complete:
            if not (r['fresh'] and r['named']==r['regions']==n):
                previous=None;streak=0;window=[];continue
            if (previous is None or r['epoch']!=previous['epoch'] or r['sdk']!=previous['sdk']+1 or
                    r['ids']!=previous['ids'] or not 0<r['receive_ns']-previous['receive_ns']<=180_000_000):
                streak=0;window=[]
            previous=r;streak+=1;longest=max(streak,longest);window.append(r['receive_ns'])
            if len(window)>=5 and window[-1]-window[0]>=250_000_000:windows+=1;window=[]
        result[f'{n}_named_same_frame']=dict(longest_consecutive=longest,disjoint_timing_windows=windows)
    (out/'report.json').write_text(json.dumps(result,indent=2),encoding='utf8')
    print(json.dumps(result))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('video',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--start',type=int,required=True);p.add_argument('--count',type=int,required=True)
    p.add_argument('--bench-fps',type=float,help='synthetic delivery cadence; never changes the recorded AVI')
    p.add_argument('--limited-cohorts',action='store_true',help='stress scheduling on smaller real scenes: 2 priority / 4 total slots')
    p.add_argument('--sample-fps',type=float,help='sample at original motion speed, retain original SDK numbers including skips')
    p.add_argument('--profile-tiles',action='store_true',help='record per-tile CPU/CUDA stage timing')
    p.add_argument('--cooperative-survey',action='store_true')
    a=p.parse_args();run(a.video,a.output,a.start,a.count,a.bench_fps,a.limited_cohorts,a.sample_fps,a.profile_tiles,a.cooperative_survey)
