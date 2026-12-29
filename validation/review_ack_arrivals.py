"""Pixel/ACK replay of individual core transfers. No camera, serial or output API."""
import argparse
from bisect import bisect_left
from collections import deque
import csv
import json
import math
from pathlib import Path

import cv2
import numpy as np

from dmf.experiment.config import load_config
from dmf.vision.auto_move import locate_field
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.shadow_step import CoreGrid
from dmf.vision.whole_chip_geometry import Tile, extract_tile, plan_tiles, stitch_core


def rows(path):
    with path.open(encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))


def core_pair(changes):
    if len(changes)!=2:return None
    off=[int(k) for k,v in changes.items() if v==0]
    on=[int(k) for k,v in changes.items() if v==1]
    if len(off)!=1 or len(on)!=1:return None
    s,t=off[0],on[0]
    if min(s,t)<1 or max(s,t)>400:return None
    return (s,t) if sum(abs(a-b) for a,b in zip(divmod(s-1,20),divmod(t-1,20)))==1 else None


def segment(im,roi,model):
    x,y,w,h=roi
    mask=np.zeros((h,w),np.uint8)
    for tile in plan_tiles(im.shape,roi):
        pred,=model.predict_batch([extract_tile(im,tile)])
        stitch_core(mask,pred,Tile(tile.core_x-x,tile.core_y-y,tile.core_w,tile.core_h))
    return mask


def stable(buf,state,fraction):
    shift=np.linalg.norm(np.ptp([a['xy_cell'] for a in buf],axis=0))*3.2
    return (shift<=state['arrival_max_centroid_span_mm'] and
            np.ptp([a[fraction] for a in buf])<=state['arrival_max_coverage_span'])


def rest_limit(pre,state,pitch):
    """Use only the most recent unbroken, stable source observations before the request."""
    buf=deque()
    for r in reversed(pre):
        if (not r['valid'] or not r['center_source'] or r['source_fraction']<state['eta_arr']
                or r['target_fraction']>state['eta_release'] or r['foreign_part']):break
        if buf and (buf[0]['sdk']!=r['sdk']+1 or r['epoch']!=buf[0]['epoch'] or
                    not 0<buf[0]['ns']-r['ns']<=180_000_000):break
        buf.appendleft(r)
        if len(buf)>=state['arrival_frames'] and buf[-1]['ns']-r['ns']>=state['arrival_duration_s']*1e9:
            if not stable(buf,state,'source_fraction'):break
            return dict(first=r['avi'],last=buf[-1]['avi'],epoch=r['epoch'],
                        rear_limit=max(v['rear_extent'] for v in buf)+math.sqrt(2)/pitch)
    return None


def tail_pass(r,state,mode,rest):
    if not r['valid'] or not r['body']:return False
    if mode=='zero':return r['source_px']==0
    if r['foreign_part'] or r['source_fraction']>state['eta_release']:return False
    if mode=='fraction':return True
    if mode!='compact':raise ValueError(mode)
    return bool(rest and r['epoch']==rest['epoch'] and r['rear_extent']<=rest['rear_limit'])


def window(seq,state,gap,adjacent,mode='zero',rest=None,end_only=False):
    buf=deque()
    for index,r in enumerate(seq):
        if not tail_pass(r,state,mode,rest):
            buf.clear();continue
        if buf and (r['epoch']!=buf[-1]['epoch'] or r['sdk']<=buf[-1]['sdk'] or
                    not 0<r['ns']-buf[-1]['ns']<=gap*1e9 or (adjacent and r['sdk']!=buf[-1]['sdk']+1)):
            buf.clear()
        buf.append(r)
        span=state['arrival_duration_s']*1e9;n=state['arrival_frames']
        while len(buf)>n and r['ns']-buf[1]['ns']>=span:buf.popleft()
        if len(buf)<n or r['ns']-buf[0]['ns']<span:continue
        if (not end_only or index==len(seq)-1) and stable(buf,state,'target_fraction'):
            return dict(first=buf[0]['avi'],last=r['avi'],count=len(buf),span_ms=round((r['ns']-buf[0]['ns'])/1e6,1))
    return None


def group_proposal(moves, histories, templates, state, *, seq, ack_ns, epoch, now_ns,
                   registered, reservations_safe, holds_verified):
    """Read-only predicate. Missing electrical, geometric, timing or reservation evidence vetoes."""
    if not (registered and reservations_safe and holds_verified and moves and seq is not None
            and epoch is not None and ack_ns is not None and 0<ack_ns<=now_ns):return False
    cells=[cell for pair in moves.values() for cell in pair]
    if len(cells)!=len(set(cells)):return False
    latest=set()
    for identity,(src,dst) in moves.items():
        if not core_pair({src:0,dst:1}):return False
        series=histories.get(identity,[])
        if not series:return False
        checked=[]
        for r in series:
            returned=r.get('returned_ns')
            ok=(r['epoch']==epoch and r['sequence']==seq and r['mover']==identity and
                (r['source'],r['target'])==(src,dst) and returned is not None and
                ack_ns<r['ns']<=returned<=now_ns and returned-r['ns']<=250_000_000)
            checked.append(dict(r,valid=r['valid'] and ok))
        last=checked[-1]
        if now_ns-last['ns']>250_000_000:return False
        if not window(checked,state,.18,True,'compact',templates.get(identity),end_only=True):return False
        latest.add((last['epoch'],last['sdk'],last['ns']))
    return len(latest)==1


def sampled(seq,base):
    bins={}
    for r in seq:
        at=(r['ns']-base)/125_000_000;k=round(at);err=abs(k-at)
        if k not in bins or err<bins[k][0]:bins[k]=(err,r)
    return [r for _,r in bins.values()]


def run(video,identity_dir,out):
    stamps=rows(video.with_suffix('.timestamps.csv'));times=[int(r['host_receive_perf_counter_ns']) for r in stamps]
    events=rows(video.with_suffix('.electrodes.csv'));elec=rows(video.with_suffix('.frame_electrodes.csv'))
    trace=json.loads((identity_dir/'frames.json').read_text(encoding='utf8'))
    ref=json.loads((identity_dir/'review.json').read_text(encoding='utf8'))
    if Path(ref['source']).resolve()!=video.resolve() or len(trace)!=len(stamps) or len(elec)!=len(trace):
        raise ValueError('different AVI/trace')
    if any(a>=b for a,b in zip(times,times[1:])):raise ValueError('nonmonotonic acquisition')
    for i,(s,e,r) in enumerate(zip(stamps,elec,trace)):
        if not (i==r['avi']==int(e['video_frame_index'])==int(s['video_frame_index']) and
                r['sdk']==int(s['sdk_frame_number']) and int(e['host_receive_perf_counter_ns'])==times[i]):
            raise ValueError('source index, raw SDK identity or time mismatch')
    out.mkdir(parents=True,exist_ok=False)
    cap=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
    config=load_config(Path(__file__).resolve().parents[1]/'configs/chapter2_experiment.yaml')['state']
    model=NativeTileG4Predictor('models/g4_unet')
    tasks=[];excluded=[];timeline=[];panels=[]
    try:
        ok,first=cap.read()
        if not ok or (field:=locate_field(first)) is None:raise ValueError('no chip reference')
        grid=CoreGrid(field.corners)
        requests={e['request_id']:e for e in events if e['event']=='transaction_requested'}
        stops=[int(e['host_perf_counter_ns']) for e in events if e['event'] in
               ('transaction_requested','all_off_requested','state_unknown','transaction_failed')]
        for ack in (e for e in events if e['event']=='applied'):
            seq=int(ack['sequence']);pair=core_pair(json.loads(ack['changes']))
            if not pair:excluded.append(dict(sequence=seq,changes=ack['changes']));continue
            req=requests[ack['request_id']];ns=int(ack['host_perf_counter_ns']);start=bisect_left(times,ns)
            if not (req['sequence']==ack['sequence'] and json.loads(req['changes'])==json.loads(ack['changes'])
                    and any(e['request_id']==req['request_id'] and e['line']==f'ACK:{seq}:APPLIED'
                            and int(e['host_perf_counter_ns'])==ns for e in events)):
                raise ValueError('unpaired APPLIED')
            stop=bisect_left(times,next((v for v in stops if v>ns),times[-1]+1))
            before=bisect_left(times,int(req['host_perf_counter_ns']))
            src,dst=pair
            def source_ids(j):
                active=json.loads(elec[j]['confirmed_active_ids'] or '[]')
                if elec[j]['state_status']!='confirmed' or src not in active or dst in active:return []
                located={k:grid.cell(v) for k,v in trace[j]['observed'].items()}
                return [] if dst in located.values() else [k for k,v in located.items() if v==src]
            ids=source_ids(before-1) if before>=2 else []
            mover=ids[0] if len(ids)==1 and source_ids(before-2)==ids else None
            polygons=[grid.polygon(k) for k in pair]
            bounds=np.vstack(polygons);pad=.62*field.pitch
            x,y=np.floor(bounds.min(axis=0)-pad).astype(int);rr,bb=np.ceil(bounds.max(axis=0)+pad).astype(int)
            if x<0 or y<0 or rr>first.shape[1] or bb>first.shape[0]:raise ValueError('ROI touches image boundary')
            roi=tuple(map(int,(x,y,rr-x,bb-y)))
            # Assign each pixel centre to exactly one logical cell, including border pixels.
            yy,xx=np.mgrid[y:bb,x:rr]
            uv=np.floor(cv2.perspectiveTransform(np.stack((xx,yy),axis=-1).astype(np.float32),grid.forward))
            masks=[(uv[:,:,0]==(eid-1)%20)&(uv[:,:,1]==(eid-1)//20) for eid in pair]
            points=[np.int32(np.rint(poly-[x,y])) for poly in polygons]
            cells=[];raw_crops={};overlays={};pose=False;pre=[]
            prestart=bisect_left(times,int(req['host_perf_counter_ns'])-500_000_000)
            direction=(np.array(divmod(dst-1,20))-np.array(divmod(src-1,20)))[::-1]
            cap.set(cv2.CAP_PROP_POS_FRAMES,prestart)
            for i in range(prestart,stop):
                ok,im=cap.read()
                if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1:raise ValueError('misaligned decoder')
                if before<=i<start:continue
                if i==prestart or (i-start)%19==0:
                    f=locate_field(im)
                    pose=bool(f and max(math.dist(a,b) for a,b in zip(f.corners,field.corners))<=.45*field.pitch)
                stamp=stamps[i];expected=trace[i]['observed'].get(mover)
                active=json.loads(elec[i]['confirmed_active_ids'] or '[]')
                binding=(src in active and dst not in active) if i<before else (src not in active and dst in active)
                valid=bool(pose and expected and elec[i]['state_status']=='confirmed' and binding)
                r=dict(sequence=seq,source=src,target=dst,avi=i,sdk=int(stamp['sdk_frame_number']),epoch=int(stamp['capture_epoch']),
                       ns=times[i],mover=mover,valid=False,center=False,body=False,target_fraction=None,
                       source_px=None,other_source_px=None,source_fraction=None,xy_cell=None,center_source=False,
                       rear_extent=None,foreign_part=None)
                crop=im[y:bb,x:rr].copy();overlay=crop.copy()
                if valid:
                    mask=segment(im,roi,model)
                    n,labels,stats,centers=cv2.connectedComponentsWithStats(mask)
                    hit=[j for j in range(1,n) if stats[j,4]>=config['min_area_px'] and
                         math.dist(centers[j]+[x,y],expected)<=.25*field.pitch]
                    if len(hit)==1:
                        j=hit[0];l,t,w,h,area=stats[j];pt=centers[j]+[x,y];body=labels==j
                        other=[v for k,v in trace[i]['observed'].items() if k!=mover]
                        if l>0 and t>0 and l+w<roi[2] and t+h<roi[3] and not any(math.dist(pt,v)<=.5*field.pitch for v in other):
                            sp=int(np.sum(body & masks[0]));tp=int(np.sum(body & masks[1]))
                            ot=int(np.sum((labels!=0)&~body&masks[0]));center=grid.cell(pt)==dst
                            r.update(valid=True,center=center,body=bool(center and tp/area>=config['eta_arr']),
                                     target_fraction=tp/int(area),source_px=sp,other_source_px=ot,
                                     source_fraction=sp/int(area),xy_cell=grid.coordinates(pt).tolist())
                            contours,_=cv2.findContours(body.astype(np.uint8),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
                            vertices=np.concatenate(contours).astype(np.float32)
                            vertices+=np.float32([x,y])
                            rear=float(np.dot(grid.coordinates(pt),direction)-
                                       np.min(cv2.perspectiveTransform(vertices,grid.forward)[:,0,:]@direction))
                            counts=np.bincount(labels[masks[0]|masks[1]],minlength=n)
                            counts[[0,j]]=0
                            r.update(rear_extent=rear,center_source=grid.cell(pt)==src,
                                     foreign_part=bool(np.any(counts>=config['min_area_px'])))
                            cv2.drawContours(overlay,contours,-1,(255,225,40),1)
                if i<before:
                    pre.append(r);continue
                for poly,color in zip(points,[(30,190,250),(72,230,100)]):cv2.polylines(overlay,[poly],True,color,1)
                raw_crops[i]=crop;overlays[i]=overlay;cells.append(r);timeline.append(r)
            first_at=lambda pred:next((r['avi'] for r in cells if pred(r)),None)
            rest=rest_limit(pre,config,field.pitch)
            strict=window(cells,config,.18,True)
            area_win=window(cells,config,.18,True,'fraction')
            compact=window(cells,config,.18,True,'compact',rest)
            thin=window(sampled(cells,times[0]),config,.25,False,'compact',rest)
            summary=dict(sequence=seq,source=src,target=dst,id=mover,first_frame=start,last_frame=stop-1,
                valid_frames=sum(r['valid'] for r in cells),center_first=first_at(lambda r:r['center']),
                body_first=first_at(lambda r:r['body']),tail_free_first=first_at(lambda r:r['body'] and r['source_px']==0),
                strict_zero_window=strict,area_only_window=area_win,rest_template=rest,
                compact_window=compact,sampled_compact_window=thin)
            summary['ack_to_compact_capture_ms']=None if not compact else round((times[compact['last']]-ns)/1e6,1)
            tasks.append(summary);print(seq,summary,flush=True)
            views=[]
            for name,i in [('ACK',start),('center',summary['center_first']),('body',summary['body_first']),
                           ('area',area_win['last'] if area_win else None),
                           ('compact',compact['last'] if compact else None),('last',stop-1)]:
                panel=np.full((306,176,3),245,np.uint8)
                if i is not None:
                    a=overlays[i];scale=min(169/a.shape[1],139/a.shape[0]);size=(round(a.shape[1]*scale),round(a.shape[0]*scale))
                    for top,pic in [(25,raw_crops[i]),(165,a)]:
                        panel[top:top+size[1],:size[0]]=cv2.resize(pic,size,interpolation=cv2.INTER_AREA)
                cv2.putText(panel,f'{seq} {name}: {i if i is not None else "-"}',(2,16),0,.38,(30,30,30),1,cv2.LINE_AA)
                views.append(panel)
            panels.append(np.hstack(views))
        if panels:cv2.imencode('.jpg',np.vstack(panels))[1].tofile(out/'review.jpg')
    finally:cap.release()
    with (out/'frame-evidence.csv').open('x',encoding='utf-8-sig',newline='') as fp:
        writer=csv.DictWriter(fp,fieldnames=timeline[0]);writer.writeheader();writer.writerows(timeline)
    (out/'review.json').write_text(json.dumps(dict(video=str(video.resolve()),identity_replay=str(identity_dir.resolve()),
        scope='ordered pixel replay, optical core projection, host receive clock; no inference latency claim, independent GT or actuator permission',
        corners=field.corners,pitch_px=field.pitch,state=config,transfers=tasks,excluded=excluded,control_output=False),indent=2),encoding='utf8')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('video',type=Path);p.add_argument('identity_replay',type=Path);p.add_argument('output',type=Path)
    a=p.parse_args();run(a.video,a.identity_replay,a.output)
