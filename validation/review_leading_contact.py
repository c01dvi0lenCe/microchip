"""Read-only A->B head contact with an explicitly named adjacent C. No actuation API."""
import argparse
import csv
import json
import math
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.shadow_step import CoreGrid
from validation.review_ack_arrivals import core_pair, rows, segment


from dmf.vision.contact_geometry import copper_bounds


def marks(records,pixels='inner_px'):
    first=confirmed=None
    streak=[];previous=None
    for r in records:
        if r['valid'] and r[pixels] and first is None:first=r['avi']
        if (not r['valid'] or not r[pixels] or previous is None or
                r['sdk']!=previous['sdk']+1 or r['epoch']!=previous['epoch'] or
                not 0<r['ns']-previous['ns']<=180_000_000):
            streak=[]
        if r['valid'] and r[pixels]:
            streak.append(r)
            if len(streak)>=5 and r['ns']-streak[0]['ns']>=250_000_000 and confirmed is None:
                confirmed=r['avi']
        previous=r
    return first,confirmed


def run(audit,seq,next_id,out):
    report=json.loads((audit/'review.json').read_text(encoding='utf8'))
    step=next(s for s in report['transfers'] if s['sequence']==seq)
    a,b,identity=step['source'],step['target'],step['id']
    if not identity or next_id==a or not core_pair({b:0,next_id:1}):
        raise ValueError('requires bound ID and explicit forward or turning B->C step')
    video=Path(report['video'])
    trace=json.loads((Path(report['identity_replay'])/'frames.json').read_text(encoding='utf8'))
    history={int(r['avi']):r for r in rows(audit/'frame-evidence.csv') if int(r['sequence'])==seq}
    elec=rows(video.with_suffix('.frame_electrodes.csv'))
    events=rows(video.with_suffix('.electrodes.csv'))
    req=next(int(r['host_perf_counter_ns']) for r in events
             if r['event']=='transaction_requested' and r['sequence']==str(seq))
    grid=CoreGrid(report['corners']);pitch=report['pitch_px']
    ref_i=max(i for i,r in enumerate(elec) if int(r['host_receive_perf_counter_ns'])<req)
    if any(grid.cell(p) in (b,next_id) for p in trace[ref_i]['observed'].values()):
        raise ValueError('reference B or C is occupied')
    points=np.vstack([grid.polygon(k) for k in (a,b,next_id)])
    origin=np.floor(points.min(axis=0)-pitch*.55).astype(int)
    end=np.ceil(points.max(axis=0)+pitch*.55).astype(int)
    x,y=origin;right,bottom=end;w,h=end-origin
    roi=tuple(map(int,(x,y,w,h)))
    cap=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
    model=NativeTileG4Predictor('models/g4_unet')
    out.mkdir(parents=True,exist_ok=False)
    evidence=[];images={};passed_b=False
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES,ref_i)
        ok,ref=cap.read()
        if not ok or min(origin)<0 or right>ref.shape[1] or bottom>ref.shape[0]:raise ValueError('invalid reference')
        reference=ref[y:bottom,x:right]
        def centre(cell):return np.rint(grid.polygon(cell).mean(axis=0)-origin).astype(int)
        _,_,b_inner,_=copper_bounds(reference,centre(b),pitch)
        c_outer,c_nominal,c_inner,levels=copper_bounds(reference,centre(next_id),pitch)
        # Use an independent textured patch beside B/C to monitor local camera translation.
        row,col=divmod(b-1,20);dr,dc=np.array(divmod(next_id-1,20))-[row,col]
        # A patch extends 0.62 pitch from its centre; an immediate neighbour
        # would include part of the moving footprint and corrupt the drift test.
        side=next((cell for s in (2,-2,3,-3) for r,k in [(row+dc*s,col+dr*s)] if 0<=r<20 and 0<=k<20
                   for cell in [20*r+k+1] if all(max(abs(r-rr),abs(k-cc))>=2
                       for rr,cc in (divmod(z-1,20) for z in (a,b,next_id)))),None)
        if side is None:raise ValueError('no stationary reference')
        anchor=np.rint(grid.polygon(side).mean(axis=0)).astype(int)
        ax,ay=anchor;rad=round(.62*pitch);margin=6
        template=cv2.cvtColor(ref[ay-rad:ay+rad,ax-rad:ax+rad],cv2.COLOR_BGR2GRAY)
        def annotated(im,body=None):
            overlay=im.copy()
            for mask,color in [(c_outer,(180,180,180)),(c_inner,(40,185,255)),(body,(250,210,0))]:
                if mask is not None:
                    cs,_=cv2.findContours(mask.astype(np.uint8),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
                    cv2.drawContours(overlay,cs,-1,color,1)
            return overlay
        images[ref_i]=(reference.copy(),annotated(reference))
        cap.set(cv2.CAP_PROP_POS_FRAMES,step['first_frame'])
        for i in range(step['first_frame'],step['last_frame']+1):
            ok,im=cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1:raise ValueError('decoder desync')
            r=history[i];active=json.loads(elec[i]['confirmed_active_ids'] or '[]')
            sdk=int(r['sdk']);ns=int(r['ns']);epoch=int(r['epoch'])
            if ns!=int(elec[i]['host_receive_perf_counter_ns']) or sdk!=trace[i]['sdk']:raise ValueError('sidecar mismatch')
            patch=im[ay-rad-margin:ay+rad+margin,ax-rad-margin:ax+rad+margin]
            score=cv2.matchTemplate(cv2.cvtColor(patch,cv2.COLOR_BGR2GRAY),template,cv2.TM_CCOEFF_NORMED)
            _,corr,_,offset=cv2.minMaxLoc(score);shift=np.array(offset)-margin
            obs=trace[i]['observed'];p=obs.get(identity)
            ok=bool(r['valid']=='True' and p and b in active and a not in active and next_id not in active
                    and corr>=.92 and max(abs(shift))<margin and
                    not any(grid.cell(v)==next_id for k,v in obs.items() if k!=identity))
            obsrow=dict(avi=i,sdk=sdk,ns=ns,epoch=epoch,valid=False,outer_px=None,nominal_px=None,inner_px=None,
                        separation_outer_px=None,registration_score=round(corr,4),shift_xy=shift.tolist())
            # Translate the raw crop into reference coordinates without resampling G4 masks.
            ox,oy=origin+shift;roi_i=tuple(map(int,(ox,oy,w,h)));crop=im[oy:oy+h,ox:ox+w];body=None
            if ok:
                mask=segment(im,roi_i,model)
                n,labels,stats,cs=cv2.connectedComponentsWithStats(mask)
                ids=[k for k in range(1,n) if stats[k,4]>=report['state']['min_area_px']
                     and math.dist(cs[k]+[ox,oy],p)<=.25*pitch]
                if len(ids)==1:
                    j=ids[0];l,t,bw,bh,_=stats[j]
                    if l>0 and t>0 and l+bw<w and t+bh<h and not any(
                            k!=identity and math.dist(v,p)<.5*pitch for k,v in obs.items()):
                        body=labels==j
                        passed_b=passed_b or bool(np.any(body & b_inner))
                        outer=int(np.count_nonzero(body & c_outer)) if passed_b else 0
                        inner=int(np.count_nonzero(body & c_inner)) if passed_b else 0
                        distance=cv2.distanceTransform(1-c_outer,cv2.DIST_L2,cv2.DIST_MASK_PRECISE)
                        nominal=int(np.count_nonzero(body & c_nominal)) if passed_b else 0
                        obsrow.update(valid=True,outer_px=outer,nominal_px=nominal,inner_px=inner,
                                      separation_outer_px=round(float(distance[body].min()),2))
            if not obsrow['valid']:passed_b=False
            evidence.append(obsrow);images[i]=(crop.copy(),annotated(crop,body))
    finally:cap.release()
    valid=[v for v in evidence if v['valid']]
    if not valid:raise ValueError('no valid observations')
    first,confirmed=marks(evidence)
    nominal,nominal_window=marks(evidence,'nominal_px')
    possible=next((r['avi'] for r in valid if r['outer_px']),None)
    closest=max(valid,key=lambda r:(r['inner_px'],r['outer_px'],-r['separation_outer_px']))
    result=dict(sequence=seq,route=[a,b,next_id],id=identity,video=str(video),zero_based=True,
                reference=ref_i,frames=[evidence[0]['avi'],evidence[-1]['avi']],valid=len(valid),
                copper_contrast_levels=levels,first_outer=possible,first_nominal=nominal,
                nominal_contact_window_end=nominal_window,first_inner=first,
                confirmed_inner_capture_frame=confirmed,closest=closest,
                scope='pre-command copper proxy; optical only; no runtime latency or physical contact proof',
                control_output=False)
    panels=[]
    for title,index in [('Reference',ref_i),('Centroid in B',step['center_first']),
                        ('Possible C',possible),('Nominal C',nominal),('Inner C',first),('Confirmed C',confirmed),
                        ('Closest',closest['avi']),('Last',evidence[-1]['avi'])]:
        if index is None:continue
        raw,overlay=images[index];panel=np.vstack([raw,overlay])
        panel=cv2.copyMakeBorder(panel,28,3,3,3,cv2.BORDER_CONSTANT,value=(250,250,250))
        cv2.putText(panel,f'{title}: {index}',(5,19),cv2.FONT_HERSHEY_SIMPLEX,.49,(25,25,25),1,cv2.LINE_AA)
        panels.append(panel)
    cv2.imencode('.png',np.hstack(panels))[1].tofile(out/'contact.png')
    with (out/'frames.csv').open('x',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=evidence[0]);writer.writeheader();writer.writerows(evidence)
    (out/'review.json').write_text(json.dumps(result,indent=2),encoding='utf8')
    return result


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('audit',type=Path);cli.add_argument('sequence',type=int)
    cli.add_argument('next_electrode',type=int);cli.add_argument('output',type=Path)
    args=cli.parse_args();print(run(args.audit,args.sequence,args.next_electrode,args.output))
