"""Review returned task frames against a previous full-field replay, not human GT."""
import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np


def read_rows(path):
    with path.open(encoding='utf-8-sig',newline='') as fp:return list(csv.DictReader(fp))


def cadence_windows(rows,stamps,*,adjacent):
    """Visibility opportunities only; invalid/ambiguous observations break both rules."""
    windows=[];buf=[]
    for sdk,_,active,fresh in rows:
        epoch,t=stamps[sdk]
        if not active or not fresh:
            buf=[];continue
        if buf:
            old,old_epoch,old_t=buf[-1]
            if (epoch!=old_epoch or sdk<=old or (adjacent and sdk!=old+1)
                    or not 0<t-old_t<=(.18 if adjacent else .25)):buf=[]
        buf.append((sdk,epoch,t))
        if len(buf)>=5 and t-buf[0][2]>=.25:
            windows.append(dict(first_sdk=buf[0][0],last_sdk=sdk,span_s=round(t-buf[0][2],4),
                max_gap_s=round(max(b[2]-a[2] for a,b in zip(buf,buf[1:])),4)))
            buf=[]
    return windows


def save_examples(run,source,groups,observations,pitch):
    import cv2
    fresh=[r for r in groups if r['fresh']=='True' and r['ids']]
    if not fresh:return
    def measurement(r):
        return observations[int(r['sdk']),int(r['receive_ns'])]['centers']
    xy=np.array([v for r in fresh for v in measurement(r).values() if v])
    l,t=np.maximum(0,np.floor(xy.min(axis=0)-.9*pitch)).astype(int)
    right,bottom=np.ceil(xy.max(axis=0)+.9*pitch).astype(int)
    cap=cv2.VideoCapture(source);panels=[]
    try:
        for i in np.linspace(0,len(fresh)-1,6,dtype=int):
            r=fresh[i];avi=int(r['avi'])
            cap.set(cv2.CAP_PROP_POS_FRAMES,avi);ok,im=cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=avi+1:raise ValueError('image example not aligned')
            crop=im[t:bottom,l:right];scale=min(440/crop.shape[1],430/crop.shape[0])
            img=cv2.resize(crop,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA)
            for rid,v in measurement(r).items():
                if v is None or rid not in r['ids'].split(','):continue
                x,y=np.rint((np.asarray(v)-[l,t])*scale).astype(int)
                color=(0,210,255) if rid in r['priority_ids'].split(',') else (215,230,230)
                cv2.drawMarker(img,(x,y),color,cv2.MARKER_CROSS,8,1)
                cv2.putText(img,rid,(x+6,y-6),0,.46,(0,0,0),3,cv2.LINE_AA)
                cv2.putText(img,rid,(x+6,y-6),0,.46,color,1,cv2.LINE_AA)
            panel=cv2.copyMakeBorder(img,28,0,0,0,cv2.BORDER_CONSTANT)
            cv2.putText(panel,f'AVI {avi}',(6,19),0,.49,(245,245,245),1,cv2.LINE_AA)
            panels.append(panel)
    finally:cap.release()
    sheet=np.vstack([np.hstack(panels[:3]),np.hstack(panels[3:])])
    cv2.imencode('.jpg',sheet)[1].tofile(run/'frame-examples.jpg')


def summarize(run,reference,examples=False):
    report=json.loads((run/'report.json').read_text(encoding='utf8'))
    ref=json.loads((reference/'review.json').read_text(encoding='utf8'))
    if Path(ref['source']).resolve()!=Path(report['source']).resolve():raise ValueError('different source AVI')
    pitch=ref['field']['pitch']
    frames={f['avi']:f for f in json.loads((reference/'frames.json').read_text(encoding='utf8'))}
    release=read_rows(run/'release.csv')
    input_index={int(r['sdk']):i for i,r in enumerate(release)}
    observations={};oversubscribed=0
    for e in read_rows(run/'worker/events.csv'):
        if e['event']=='auto_group':
            oversubscribed+=bool(json.loads(e['detail']).get('priority_overload'))
        if e['event']=='move_observation':
            d=json.loads(e['detail'])
            observations[(int(e['capture_identity']),d['ns'])]=d
    by_id=defaultdict(list);differences=[];other_closer=0;unmatched=0
    groups=[r for r in read_rows(run/'returns.csv') if r['kind']!='partial']
    epoch_by_sdk={int(r['sdk']):r['epoch'] for r in groups}
    stamps={int(r['sdk']):(epoch_by_sdk.get(int(r['sdk'])),float(r['t_s'])) for r in release}
    for r in groups:
        sdk=int(r['sdk']);ns=int(r['receive_ns']);frame=frames[int(r['avi'])]
        if frame['sdk']!=sdk:raise ValueError('SDK/AVI mismatch')
        d=observations[sdk,ns];names=r['ids'].split(',');priority=r['priority_ids'].split(',')
        for k,state in d['states'].items():
            fresh=r['fresh']=='True' and k in names and state=='following'
            by_id[k].append((sdk,ns,k in priority,fresh))
            if not fresh:continue
            other=frame['observed'];xy=d['centers'][k]
            if k not in other:unmatched+=1;continue
            error=math.dist(xy,other[k]);differences.append(error)
            other_closer+=any(math.dist(xy,v)<error for j,v in other.items() if j!=k)
    drops={}
    for k,rows in sorted(by_id.items()):
        best=streak=windows=0;prev=None;window=[]
        for sdk,ns,active,fresh in rows:
            if not active or not fresh:
                prev=None;window=[];streak=0;continue
            if prev is None or sdk!=prev[0]+1 or not 0<ns-prev[1]<=180_000_000:
                streak=0;window=[]
            prev=(sdk,ns);streak+=1;best=max(best,streak);window.append(ns)
            if len(window)>=5 and ns-window[0]>=250_000_000:windows+=1;window=[]
        longest_sampled=sampled_run=0;prev=None
        for sdk,ns,active,fresh in rows:
            idx=input_index[sdk]
            if not (active and fresh):
                sampled_run=0;prev=None;continue
            if prev is None or idx!=prev[0]+1 or not 0<ns-prev[1]<=180_000_000:sampled_run=0
            sampled_run+=1;longest_sampled=max(longest_sampled,sampled_run);prev=(idx,ns)
        drops[k]=dict(looks=len(rows),fresh_named=sum(r[3] for r in rows),
                      priority_looks=sum(r[2] for r in rows),longest_fresh_priority=best,
                      longest_successive_priority_inputs=longest_sampled,disjoint_priority_windows=windows)
        if report.get('sample_fps_on_original_clock'):
            for rule,adjacent in [('original_adjacent',True),('bounded_gap_250ms',False)]:
                found=cadence_windows(rows,stamps,adjacent=adjacent)
                drops[k][rule]=dict(disjoint_visibility_windows=len(found),first_example=next(iter(found),None))
    result=dict(source=report['source'],scope='old AVI, replay cadence, no actuation; reference is another G4 run, not independent truth',
                whole_scene_reference=str(reference),input=report['input_count'],returns=len(groups),
                fresh=sum(r['fresh']=='True' for r in groups),overload_groups=oversubscribed,
                p95_ms=float(np.percentile([float(r['age_ms']) for r in groups],95)) if groups else None,
                drops=drops,paired_centers=len(differences),unpaired_named=unmatched,
                paired_max_distance_px=max(differences,default=None),closer_to_other_reference_id=other_closer,
                beyond_quarter_pitch=sum(v>pitch/4 for v in differences),control_output=False)
    (run/'motion-review.json').write_text(json.dumps(result,indent=2),encoding='utf8')
    if examples:save_examples(run,report['source'],groups,observations,pitch)
    print(json.dumps(result))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('run',type=Path);p.add_argument('reference',type=Path)
    p.add_argument('--examples',action='store_true')
    args=p.parse_args();summarize(args.run,args.reference,args.examples)
