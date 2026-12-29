"""Counterfactual display review on immutable recorded G4 inputs and original GUI returns."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.auto_move import MovingField, Track, locate_field
from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.session_review import recording_summary
from dmf.vision.task_regions import TaskRegion
from .replay_group_step import read_csv, write_csv


@dataclass
class Evidence:
    region_id: str
    packet: FramePacket
    roi: tuple
    components: tuple
    data_valid: bool


def run(video, out):
    directory=video.with_suffix('.detection')
    stamps=read_csv(video.with_suffix('.timestamps.csv'))
    def key(r, field):
        return (int(r['capture_epoch']),int(r[field]),int(r['host_receive_perf_counter_ns']))
    saved={key(r,'sdk_frame_number'):r for r in stamps}
    groups=defaultdict(dict); timely=defaultdict(set); observed={}; schedules={};verified=0
    for r in read_csv(directory/'regions.csv'):
        k=key(r,'capture_identity'); name=r['region_id']
        if k not in saved or name in groups[k]:raise ValueError('unmatched/duplicate region')
        if r['mask_path']:
            mask=cv2.imdecode(np.fromfile(directory/r['mask_path'],np.uint8),0)
            if mask is None or hashlib.sha256(mask.tobytes()).hexdigest()!=r['mask_pixels_sha256']:
                raise ValueError('mask pixel hash mismatch')
            verified+=1
        groups[k][name]=r
    for r in read_csv(directory/'returns.csv'):
        if r['fresh']=='True' and 0<=float(r['return_age_ms'])<=250:
            timely[key(r,'sdk_frame_number')].add(r['region_id'])
    for r in read_csv(directory/'events.csv'):
        if r['event'] in ('auto_group','move_observation'):
            d=json.loads(r['detail']);k=d['epoch'],int(r['capture_identity']),d['ns']
            if r['event']=='auto_group':schedules[k]=set(d['ids'])
            else:observed[k]=d
    cap=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
    try:ok,im=cap.read()
    finally:cap.release()
    field=MovingField();field.field=locate_field(im) if ok else None
    if field.field is None:raise ValueError('no chip in starting frame')
    trace=[]
    for k,rows in sorted(groups.items(),key=lambda v:v[0][2]):
        if k not in observed or schedules.get(k)!=rows.keys():raise ValueError('incomplete recorded group')
        epoch,sdk,ns=k;avi=int(saved[k]['video_frame_index'])
        packet=FramePacket(video.name,avi,float(next(iter(rows.values()))['source_timestamp_s']),
                           'recorded',im,FrameTiming(sdk,capture_epoch=epoch))
        evidence=[]
        for retired in field.tracks.keys()-rows.keys():del field.tracks[retired]
        for name,r in rows.items():
            box=tuple(json.loads(r['roi']));reg=TaskRegion(name,box,int(r['epoch']))
            parts=tuple(json.loads(r['components']))
            if name not in field.tracks:
                # Recorded windows seed spatial hints, not a confirmed measurement or physical ID.
                x,y,w,h=box
                field.tracks[name]=Track(reg,(x+w/2,y+h/2),field.field.pitch**2)
            field.tracks[name].region=reg
            evidence.append(Evidence(name,packet,box,parts,r['data_valid']=='True' and bool(r['mask_path'])))
        results,states=field.follow(evidence)
        before=sum(s=='following' for s in observed[k]['states'].values())
        after=sum(s=='following' for s in states.values())
        trace.append(dict(avi=avi,sdk=sdk,n=len(rows),timely=timely[k]==rows.keys(),before=before,
                          after=after,tentative=len(field.preview_candidates),
                          states=json.dumps(states),centers=json.dumps({r.region_id:r.components[0]['centroid_px']
                                   for r in results if r.components})))
    fresh=[r for r in trace if r['timely']]
    report=dict(source=str(video),scope='fixed logged ROI group membership, ROI-center seeds; '
                'recorded masks, capture cadence and GUI freshness unchanged; not a new live run or identity GT',
                original=recording_summary(video,directory),verified_masks=verified,
                fresh_groups=len(fresh),original_named_histogram=Counter(r['before'] for r in fresh),
                replay_named_histogram=Counter(r['after'] for r in fresh),
                originally_any_named=sum(r['before']>0 for r in fresh),
                replay_any_named=sum(r['after']>0 for r in fresh),
                replay_any_visible=sum(r['after']+r['tentative']>0 for r in fresh),control_output=False)
    out.mkdir(parents=True,exist_ok=False);write_csv(out/'frames.csv',trace)
    (out/'report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=True))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video',type=Path);parser.add_argument('output',type=Path)
    a=parser.parse_args();run(a.video,a.output)
