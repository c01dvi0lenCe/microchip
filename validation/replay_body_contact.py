"""Sample each actual APPLIED hold, never interpolate missing SDK frames or send output."""
import argparse
import csv
import json
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

import cv2
import numpy as np

from dmf.vision.bench_g4_sites import phase_measure
from dmf.vision.bench_reference import SITES
from dmf.vision.live_array_sites import rectify, measure
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.phase_body_contact import CopperReference, PhaseReview, RULE, destinations, inspect_sites
from .phase_video_cases import read_case,decoded


def run(root,name,model,folder):
    case,_=read_case(root,name,24)
    with Path(case['steps']).with_name('manifest.json').open(encoding='utf8') as f:routes=json.load(f)['routes']
    copper=CopperReference()
    cap=cv2.VideoCapture(case['video'])
    try:ok,image=cap.read()
    finally:cap.release()
    if not ok:raise ValueError('no initial reference frame')
    rect,h=rectify(image,with_transform=True)
    ap=measure(rect,SITES)
    mask,=model.predict_batch([rect])
    parts=cv2.connectedComponentsWithStats((mask!=0).astype('uint8'))
    copper.prepare(name,rect,h,parts,{**ap[0],**ap[1]},source=image)
    summary=[]
    with (folder/(name+'_frames.csv')).open('x',encoding='utf-8-sig',newline='') as f:
        writer=None
        for phase in range(case['phase']+1):
            last=phase==case['phase']
            case_k,rows=read_case(root,name,0,phase=phase,minimum=0)
            tasks=destinations(routes,phase)
            if {n:t[0] for n,t in tasks.items()}!=case_k['targets']:raise ValueError('route/receipt mismatch')
            # Two short contiguous media windows per hold, preserve every gap in original SDK IDs.
            chosen=rows[-24:] if last else [r for i,r in enumerate(rows) if i<6 or i>=len(rows)-6]
            gate=PhaseReview();peak=complete=0;contact=Counter();used=[];focus={}
            for r,image in (decoded(case_k,chosen) if chosen else ()):
                t=perf_counter_ns();rect,h=rectify(image,with_transform=True);ap=measure(rect,SITES)
                observations={}
                def inspect(parts,hints,sites):
                    copper.prepare(name,rect,h,parts,hints,source=image,deadline=t+180_000_000)
                    observations.update(inspect_sites(parts,hints,sites,tasks,copper,case['excluded']))
                phase_measure(rect,image,h,model,ap,targets=case_k['targets'].values(),frame=r['sdk'],
                              deadline=t+180_000_000,inspect=inspect)
                elapsed=perf_counter_ns()-t;now=r['received_ns']+elapsed
                gate.add(phase+1,r['epoch'],r['sdk'],r['received_ns'],now,case_k['anchor'],observations)
                result=gate.states(phase+1,r['epoch'],now)
                total=sum(v['arrived'] for v in result.values());peak=max(peak,total)
                complete+=int(bool(tasks) and total==len(tasks));used.append(elapsed/1e6)
                for n,raw in observations.items():
                    state=result.get(n,{})
                    contact[raw['contact']]+=1
                    row=dict(phase=phase,task=n,**r,**raw,arrived=state.get('arrived',False),step_ready=state.get('step_ready',False),
                             contact_confirmed=state.get('contact_confirmed'),age_ms=round(elapsed/1e6,2))
                    if writer is None:writer=csv.DictWriter(f,fieldnames=list(row));writer.writeheader()
                    writer.writerow(row)
                    if last and raw['b'] in (192,232,237):
                        focus.setdefault(raw['b'],[]).append(row)
            summary.append(dict(phase=phase,targets=len(tasks),samples=len(chosen),max_arrived=peak,
                                all_confirmed_frames=complete,contact_observations=dict(contact),
                                p95_compute_ms=round(float(np.percentile(used,95)),2) if used else None,
                                focus={i:dict(confirmed=sum(v['arrived'] for v in rr),
                                              rho=[min(v['rho_b'] for v in rr if v['rho_b'] is not None),
                                                   max(v['rho_b'] for v in rr if v['rho_b'] is not None)],
                                              eta=[min(v['eta_b'] for v in rr if v['eta_b'] is not None),
                                                   max(v['eta_b'] for v in rr if v['eta_b'] is not None)])
                                       for i,rr in focus.items()}))
    return dict(case=case,rule=RULE,hardware_output=False,phases=summary)


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('root',type=Path);p.add_argument('out',type=Path);args=p.parse_args()
    args.out.mkdir(parents=True,exist_ok=True)
    model=NativeTileG4Predictor('models/g4_unet')
    model.predict_batch([np.zeros((512,512,3),np.uint8)])
    for n in ('ZJU','CSE'):
        result=run(args.root,n,model,args.out)
        with (args.out/(n+'.json')).open('x',encoding='utf8') as f:json.dump(result,f,ensure_ascii=False,indent=2)
        print(n,result['phases'][-1],flush=True)
