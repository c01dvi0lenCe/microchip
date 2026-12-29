"""Read-only, frame-indexed replay of real cohorts; a smaller budget can stress alternation."""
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
from dmf.vision.phase_body_contact import CopperReference, PhaseReview, RULE, destinations, inspect_sites, review_cohort
from .phase_video_cases import read_case, decoded
from controllers.bench_layout_plan import LayoutPlan
from controllers.visual_execution import phase_permission
from dmf.vision.live_array_sites import CLEAR, PRESENT, POOLS, Window


def replay(root, out, letter, phase, pair=(), tail=0):
    case,frames=read_case(root,letter,tail,phase=phase)
    manifest=json.loads(Path(case['steps']).with_name('manifest.json').read_text(encoding='utf8'))
    routes=manifest['routes']
    outlets=frozenset(manifest['settings']['always_on_outlets'])
    plan=LayoutPlan(routes,outlets,frozenset(),run_outlets=outlets)
    board=Window();eligible=[]
    tasks=destinations(routes,phase)
    if any(n not in tasks for n in pair):raise ValueError('pair is not in phase')
    model=NativeTileG4Predictor('models/g4_unet')
    cap=cv2.VideoCapture(case['video'])
    try:ok,first=cap.read()
    finally:cap.release()
    if not ok:raise ValueError('missing initial image')
    rect,h=rectify(first,with_transform=True);ap=measure(rect,SITES)
    mask,=model.predict_batch([rect])
    copper=CopperReference()
    copper.prepare(letter,rect,h,cv2.connectedComponentsWithStats((mask!=0).astype('uint8')),
                   {**ap[0],**ap[1]},source=first)
    gate=PhaseReview();rows=[];phase_ready=[];pair_ready=[]
    for f,image in decoded(case,frames):
        ctx=(letter,phase);dom=f['epoch'];sdk=f['sdk'];ns=f['received_ns']
        begin=perf_counter_ns()
        previous=gate.states(ctx,dom,ns)
        renew=gate.due(previous,ns)
        cohort=review_cohort(tasks,sdk)
        if pair:cohort=(set(tasks)-set(pair))|{pair[sdk%len(pair)]}
        rect,h=rectify(image,with_transform=True);ap=measure(rect,SITES);data={}
        def inspect(parts,hints,sites):
            copper.prepare(letter,rect,h,parts,hints,source=image,deadline=begin+180_000_000)
            limited=bool(pair) or perf_counter_ns()>=begin+180_000_000
            data.update(inspect_sites(parts,hints,sites,tasks,copper,case['excluded'],
                                      cohort=cohort if limited else None,previous=previous,renew=renew))
        priority=[t[0] for n,t in tasks.items() if n in cohort or n in renew or not previous.get(n,{}).get('step_ready')]
        pools,sites,_,_=phase_measure(rect,image,h,model,ap,targets=priority,frame=sdk,
                      deadline=begin+180_000_000,inspect=inspect)
        now=ns+(perf_counter_ns()-begin)
        gate.add(ctx,dom,sdk,ns,now,case['anchor'],data)
        states=gate.states(ctx,dom,now)
        board.add(ctx,dom,sdk,ns,now,{**pools,**sites})
        stable=board.stable()
        if stable and board.valid(now):
            until,_=phase_permission(plan,phase,states,{i for i in range(1,401) if stable.get(i)==PRESENT},
                        {i for i in POOLS if stable.get(i)==PRESENT},
                        {i for i in range(1,401) if stable.get(i) not in (PRESENT,CLEAR)},ns)
            if until is not None and until>=now:eligible.append(f['avi'])
        ready={n for n,s in states.items() if s['step_ready']}
        if set(tasks)==ready:phase_ready.append(f['avi'])
        if pair and set(pair)<=ready:pair_ready.append(f['avi'])
        for name,r in data.items():
            s=states.get(name,{})
            rows.append(dict(avi=f['avi'],sdk=sdk,ns=ns,task=name,b=r['b'],c=r['c'],contact=r['contact'],
                             confirmed=bool(s.get('step_ready')),deferred=bool(r.get('deferred')),due=name in renew,
                             valid_count=s.get('valid_count',0),evidence_frame=s.get('evidence_frame'),
                             evidence_age_ms=s.get('evidence_age_ms'),compute_ms=round((now-ns)/1e6,2)))
    out.mkdir(parents=True,exist_ok=False)
    with (out/'frames.csv').open('x',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
    by_frame={}
    for r in rows:
        if r['confirmed']:by_frame.setdefault(r['avi'],[]).append(r['task'])
    report=dict(video=case['video'],rule=RULE,phase=phase,frames=len(frames),range=[frames[0]['avi'],frames[-1]['avi']],
                roster=len(tasks),first_by_task={n:next((r['avi'] for r in rows if r['task']==n and r['confirmed']),None)
                                               for n in tasks},full_roster_frames=phase_ready,
                max_optically_ready=max(map(len,by_frame.values()),default=0),budget_stress_pair=pair,
                pair_ready_frames=pair_ready,execution_gate_frames=eligible,
                scope='optical gate on historical pixels; no hardware, no live latency claim')
    (out/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',type=Path);p.add_argument('out',type=Path);p.add_argument('letter')
    p.add_argument('phase',type=int);p.add_argument('--pair',nargs=2,default=());p.add_argument('--tail',type=int,default=0)
    a=p.parse_args();print(replay(a.root,a.out,a.letter,a.phase,a.pair,a.tail))
