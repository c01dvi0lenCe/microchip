"""Replay a single commanded A/B/C move from original AVI and sidecars; never actuate."""
import argparse
import csv
import json
from pathlib import Path
from time import perf_counter_ns

import cv2
import numpy as np

from dmf.vision.bench_g4_sites import phase_measure
from dmf.vision.bench_reference import SITES
from dmf.vision.live_array_sites import measure, rectify
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.phase_body_contact import CopperReference, PhaseReview, inspect_sites


def table(video, suffix):
    with video.with_suffix(suffix).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def pair(command):
    changes = json.loads(command['changes'])
    on = [int(k) for k,v in changes.items() if v]
    off = [int(k) for k,v in changes.items() if not v]
    if len(on) != 1 or len(off) != 1:
        raise ValueError('not an unambiguous single transport')
    return off[0], on[0]


def run(video, seqs, out):
    out.mkdir(exist_ok=False, parents=True)
    events = table(video, '.electrodes.csv')
    requests = [r for r in events if r['event']=='transaction_requested']
    frames = table(video, '.timestamps.csv')
    electrodes = table(video, '.frame_electrodes.csv')
    if len(frames) != len(electrodes):
        raise ValueError('frame sidecar length mismatch')
    ns_key = 'host_receive_perf_counter_ns'
    model = NativeTileG4Predictor('models/g4_unet')
    model.predict_batch([np.zeros((512,512,3),np.uint8)])
    cap = cv2.VideoCapture(str(video), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 2])
    summaries=[]
    try:
        for seq in seqs:
            j=next(k for k,r in enumerate(requests) if int(r['sequence'])==seq)
            req,nxt=requests[j:j+2]
            a,b=pair(req); b2,c=pair(nxt)
            if b!=b2 or c==a or not all(1<=i<=400 for i in (a,b,c)):
                raise ValueError('next transaction does not trace an onward move')
            ack=next(int(r['host_perf_counter_ns']) for r in events if
                     r['event']=='applied' and int(r['sequence'])==seq)
            before=int(nxt['host_perf_counter_ns'])
            ref=max(i for i,r in enumerate(frames) if int(r[ns_key])<int(req['host_perf_counter_ns']))
            indices=[i for i,r in enumerate(frames) if ack<int(r[ns_key])<before]
            gate=PhaseReview(); copper=CopperReference()
            records=[]
            for start,end in ((ref,ref),(indices[0],indices[-1])):
                cap.set(cv2.CAP_PROP_POS_FRAMES,start)
                for i in range(start,end+1):
                    ok,image=cap.read()
                    if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1:
                        raise ValueError(f'AVI frame mismatch at {i}')
                    r,e=frames[i],electrodes[i]
                    ns=int(r[ns_key]); sdk=int(r['sdk_frame_number'])
                    if any(int(v['video_frame_index'])!=i for v in (r,e)) or ns!=int(e[ns_key]):
                        raise ValueError('sidecar mismatch')
                    epoch=r.get('capture_epoch') or video.stem
                    active=set(json.loads(e['confirmed_active_ids'] or '[]'))
                    begin=perf_counter_ns()
                    rect,h=rectify(image,with_transform=True); appearance=measure(rect,SITES)
                    if i==ref:
                        mask,=model.predict_batch([rect])
                        parts=cv2.connectedComponentsWithStats((mask!=0).astype('uint8'))
                        copper.prepare(epoch,rect,h,parts,{**appearance[0],**appearance[1]},source=image)
                        continue
                    observations={}
                    def inspect(parts,hints,sites):
                        copper.prepare(epoch,rect,h,parts,hints,source=image,deadline=begin+180_000_000)
                        observations.update(inspect_sites(parts,hints,sites,{'drop':(b,c,'')},copper))
                    phase_measure(rect,image,h,model,appearance,targets=(b,),frame=sdk,
                                  deadline=begin+180_000_000,inspect=inspect)
                    elapsed=perf_counter_ns()-begin
                    valid=e['state_status']=='confirmed' and b in active and not {a,c}&active
                    if valid:gate.add(seq,epoch,sdk,ns,ns+elapsed,ack,observations)
                    else:gate.reset()
                    s=gate.states(seq,epoch,ns+elapsed).get('drop',{})
                    raw=observations['drop']
                    records.append(dict(avi=i,sdk=sdk,host_ns=ns,ack_ms=round((ns-ack)/1e6,2),
                        compute_ms=round(elapsed/1e6,2),electrical_context=valid,
                        body=raw['body'],covered=raw['covered'],contact=raw['contact'],
                        confirmed=bool(s.get('contact_confirmed')),ready=bool(s.get('step_ready')),
                        reference_revision=raw['reference_revision']))
            with (out/f'seq{seq}.csv').open('x',encoding='utf-8-sig',newline='') as f:
                w=csv.DictWriter(f,fieldnames=records[0]); w.writeheader(); w.writerows(records)
            from collections import Counter
            summary=dict(seq=seq,route=[a,b,c],ref=ref,first=indices[0],last=indices[-1],
                         counts=dict(Counter(v['contact'] for v in records)),ready=sum(v['ready'] for v in records),
                         first_ready=next((v for v in records if v['ready']),None),
                         sdk_gaps=sum(max(y['sdk']-x['sdk']-1,0) for x,y in zip(records,records[1:])),
                         rejected_context=sum(not v['electrical_context'] for v in records))
            summaries.append(summary)
            print(json.dumps(summary,ensure_ascii=True),flush=True)
    finally:
        cap.release()
    (out/'summary.json').write_text(json.dumps(dict(video=str(video),source_index='AVI zero based',
        scope='offline optical site assessment, not independent GT, live latency or actuation',trials=summaries),
        indent=2,ensure_ascii=False),encoding='utf8')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('video',type=Path);p.add_argument('out',type=Path);p.add_argument('seq',nargs='+',type=int)
    args=p.parse_args();run(args.video,args.seq,args.out)
