"""Paced sensing benchmark. No SDK, GUI, serial, video encoder or actuator."""
import argparse
import json
import time
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.task_regions import TaskRegion
from dmf.vision.whole_chip_geometry import plan_tiles, TILE_SIZE
from .replay_group_step import read_csv, write_csv


def recorded_window(video, start, count):
    if not 1<=count<=96:raise ValueError('bounded replay requires 1..96 source frames')
    stamps=read_csv(video.with_suffix('.timestamps.csv'))[start:start+count] if start>=0 else []
    if len(stamps)!=count:raise ValueError('outside original recording')
    first=stamps[0]
    def matches(row):
        return (row['capture_identity']==first['sdk_frame_number'] and row['capture_epoch']==first['capture_epoch']
                and row['host_receive_perf_counter_ns']==first['host_receive_perf_counter_ns'])
    rows=[r for r in read_csv(video.with_suffix('.detection')/'regions.csv') if matches(r)]
    if not rows or len({r['region_id'] for r in rows})!=len(rows):raise ValueError('no unique recorded ROI group')
    return ([json.loads(r['roi']) for r in rows],[{'id':r['region_id']} for r in rows],
            [dict(avi=int(r['video_frame_index']),sdk=int(r['sdk_frame_number']),t_s=float(r['receive_relative_s']))
             for r in stamps])


def run(review,out,*,start=None,count=48,bench_fps=None):
    if bench_fps is not None and not 0<bench_fps<=100:raise ValueError('invalid replay FPS')
    cv2.setNumThreads(2)
    if start is None:
        data=json.loads((review/'summary.json').read_text())
        tasks=json.loads((review/'setup.json').read_text())['tasks']
        frames=read_csv(review/'group.csv');path=Path(data['video']);rois=data['rois']
    else:
        path=review;rois,tasks,frames=recorded_window(path,start,count)
    indices=[int(r['avi']) for r in frames]
    capture=cv2.VideoCapture(str(path),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
    try:
        if not capture.set(cv2.CAP_PROP_POS_FRAMES,indices[0]):raise ValueError('failed to seek')
        images=[]
        for i in indices:
            ok,im=capture.read()
            if not ok or round(capture.get(cv2.CAP_PROP_POS_FRAMES))!=i+1:raise ValueError('incorrect source frame')
            if not images:
                tiles=[t for roi in rois for t in plan_tiles(im.shape,roi)]
                x=min(t.input_x for t in tiles);y=min(t.input_y for t in tiles)
                right=max(t.input_x+TILE_SIZE for t in tiles);bottom=max(t.input_y+TILE_SIZE for t in tiles)
                if min(x,y)<0 or right>im.shape[1] or bottom>im.shape[0]:raise ValueError('requires full tile halos inside the image')
            crop=im[y:bottom,x:right].copy();crop.flags.writeable=False;images.append(crop)
    finally:capture.release()
    regions=[TaskRegion(t['id'],(a-x,b-y,w,h)) for t,(a,b,w,h) in zip(tasks,rois)]
    model=NativeTileG4Predictor('models/g4_unet',batch_size=1)
    model.predict_batch([np.full((512,512,3),255,np.uint8)])
    d=PriorityVisionDetector(lambda:model,out,regions,inspection_enabled=False,same_frame_groups=True,
                             task_period_s=.001,clock_policy='live')
    returns=[]
    def poll():
        group=d.poll_group()
        if not group:return
        p=group[0].packet
        if len(group)!=len(regions) or not all(r.packet is p for r in group):raise RuntimeError('mixed/incomplete group')
        age=(time.perf_counter_ns()-p.timing.receive_perf_counter_ns)/1e6
        returns.append(dict(avi=p.frame_id,sdk=p.capture_identity,t_s=p.timestamp_s,age_ms=age,
                            timely=all(r.mask is not None and r.data_valid for r in group) and 0<=age<=250))
    try:
        origin=time.perf_counter_ns();mono=time.monotonic_ns()
        t0=float(frames[0]['t_s'])
        for j,(row,image) in enumerate(zip(frames,images)):
            t=float(row['t_s']) if bench_fps is None else t0+j/bench_fps
            delta=round((t-t0)*1e9);due=origin+delta
            while time.perf_counter_ns()<due:poll();time.sleep(.001)
            d.submit(FramePacket('paced-replay',int(row['avi']),t,'reclocked_benchmark' if bench_fps else 'recorded_host_relative',image,
                                 FrameTiming(int(row['sdk']),mono+delta,due,clock_domain='host_monotonic')))
        # No new images after the replay clip, allow the last fresh group to return.
        until=time.monotonic()+.5
        while time.monotonic()<until and d.worker.is_alive():poll();time.sleep(.002)
        poll()
    finally:d.finish();d.worker.join()
    if d.error or d.log.error:raise RuntimeError(d.error or d.log.error)
    if returns:write_csv(out/'batch_returns.csv',returns)
    longest=count=windows=unused=0;prev=None
    for r in returns:
        if not r['timely']:
            count=unused=0;prev=None;continue
        if not prev or r['sdk']!=prev['sdk']+1 or not 0<r['t_s']-prev['t_s']<=.18:count=unused=0
        if not unused:start=r['t_s']
        unused+=1;count+=1;longest=max(longest,count);prev=r
        if unused>=5 and r['t_s']-start>=.25:windows+=1;unused=0
    matched=total=0
    for row in read_csv(out/'regions.csv') if start is None else ():
        if not row['mask_path']:continue
        i=int(row['frame_id']);name=row['region_id']
        def pixels(p):return cv2.imdecode(np.fromfile(p,np.uint8),0)
        total+=1;matched+=int(np.array_equal(pixels(out/row['mask_path']),pixels(review/name/f'{i:04}_mask.png')))
    report=dict(scope=('synthetic delivery cadence' if bench_fps else 'paced original time intervals')+
                ', cached native G4 tile halos, no capture/encoder/Tk',bench_fps=bench_fps,
                source=str(path),avi_first=indices[0],avi_last=indices[-1],fixed_regions=len(regions),
                input_frames=len(images),group_returns=len(returns),timely_groups=sum(r['timely'] for r in returns),
                p95_ms=float(np.percentile([r['age_ms'] for r in returns],95)) if returns else None,
                longest_consecutive=longest,disjoint_timing_windows=windows,masks_identical=matched,masks_checked=total,
                control_output=False)
    (out/'pace.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('review',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--avi-start',type=int,help='Use the recorded ROI group at this AVI index; benchmark timing, not identity')
    p.add_argument('--frames',type=int,default=48)
    p.add_argument('--bench-fps',type=float,help='Synthetic delivery rate; never a measured camera rate')
    a=p.parse_args();run(a.review,a.output,start=a.avi_start,count=a.frames,bench_fps=a.bench_fps)
