"""24 real tracker IDs; synthetic copper, camera frames and electrical receipts. Never controls hardware."""
import argparse
import json
import time
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.auto_detector import AutoMoveDetector
from dmf.vision.contact_trial import ContactTrial
from dmf.vision.contracts import FramePacket,FrameTiming
from dmf.planning.scheduler import schedule_multi_paths
from validation.cohort_cadence import DiskSegmenter
from validation.cohort_cadence import write_rows


def run(out,movers,blocked=False):
    out.mkdir()
    # Keep a full safety halo around parallel downstream electrodes.
    src=[(1+5*r,1+3*c) for r in range(4) for c in range(6)]
    mids=[[q,(q[0]+1,q[1]),(q[0]+2,q[1])] if i in movers else [q] for i,q in enumerate(src)]
    if schedule_multi_paths(mids)!=mids:raise AssertionError('parallel reservation not feasible')
    routes=[tuple(20*r+c+1 for r,c in mids[i]) for i in movers]
    xy=np.array([(210+20*c,150+20*r) for r,c in src])
    board=np.full((680,840,3),190,np.uint8)
    cv2.rectangle(board,(200,140),(600,540),(78,115,119),-1)
    for r in range(20):
        for c in range(20):
            x=201+20*c;y=141+20*r
            cv2.rectangle(board,(x,y),(x+17,y+17),(53,85,137),-1)
    def render(offsets):
        im=board.copy()
        for (x,y),dy in zip(xy,offsets):cv2.circle(im,(int(x),int(y+dy)),8,(4,4,4),-1)
        return im
    worker=AutoMoveDetector(DiskSegmenter,out/'detector',save_masks=False)
    trial=None;begin=None;truth={};bindings={};bad_ids=set();id_seen=set();latencies=[];source_ns=[]
    try:
        t0=time.perf_counter()
        for sdk in range(116):
            delay=t0+sdk/8-time.perf_counter()
            if delay>0:time.sleep(delay)
            if trial is None and worker.footprint is not None:
                trial=ContactTrial(worker.footprint,routes,24,render([0]*24),scope='synthetic_8fps')
                trial.receipts.emit(dict(event='initial_state',state_known=True,active_ids=[s[0] for s in routes],
                                         pending_request_ids=[]))
                worker.contact_trial=trial
            if trial and trial.ready_ns and begin is None:
                begin=sdk;changes={k:v for a,b,c in routes for k,v in ((a,0),(b,1))}
                trial.receipts.emit(dict(event='transaction_requested',request_id='sim'))
                trial.receipts.emit(dict(event='applied',request_id='sim',sequence=1,changes=changes,
                                         host_perf_counter_ns=time.perf_counter_ns()))
            offsets=np.zeros(24,int)
            if begin is not None:
                for n,i in enumerate(movers):
                    offsets[i]=min(20 if blocked and n==len(movers)-1 else 25,max(0,sdk-begin-2*n))
                    # C copper starts 31 px past A centre; disk forward radius=8.
                    if offsets[i]+8>=31:truth.setdefault(str(routes[n][0]),sdk)
            im=render(offsets);ns=time.perf_counter_ns()
            source_ns.append(ns)
            p=FramePacket('sim-contact',sdk,sdk/8,'synthetic',im,FrameTiming(sdk,time.monotonic_ns(),ns,
                          capture_epoch=1,clock_domain='host_monotonic'))
            if not worker.submit(p):raise RuntimeError(worker.error or 'submit failed')
            cutoff=time.perf_counter()+2
            while worker.processed_generation<worker.generation and time.perf_counter()<cutoff and not worker.error:
                time.sleep(.001)
            if worker.error:raise RuntimeError(worker.error)
            view=worker.poll_view()
            if view:
                for r in view[0]:
                    if view[1].get(r.region_id)!='following' or len(r.components)!=1:continue
                    k=r.region_id;pt=r.components[0]['centroid_px']
                    dist=np.linalg.norm(xy+np.column_stack((np.zeros(24),offsets))-pt,axis=1)
                    idx=int(np.argmin(dist))
                    if dist[idx]>2 or bindings.setdefault(k,idx)!=idx:bad_ids.add(k)
                    id_seen.add(k)
            latencies.append((time.perf_counter_ns()-ns)/1e6)
            if begin is not None and sdk>=begin+48:break
        roster=set(worker.field_state.tracks)
    finally:
        worker.finish();worker.worker.join()
    if trial is None:raise RuntimeError('field not found')
    report=trial.close();events=report['events']
    for e in events:
        e['source_s']=(e['capture_ns']-source_ns[0])/1e9
        e['reported_s']=(e['decision_ns']-source_ns[0])/1e9
    if events:
        write_rows(out/'events.csv',[{k:e.get(k) for k in (
            'event','id','route','ids','sdk','source_s','reported_s','age_ms','control_output')} for e in events])
    first={str(e['route'][0]):e['sdk'] for e in events if e['event']=='first_contact'}
    confirmations=[e for e in events if e['event']=='continuous_confirmation']
    group=[e['sdk'] for e in events if e['event']=='group_would_advance']
    identity_ok=(len(bindings)==len(set(bindings.values()))==24 and roster==id_seen and not bad_ids)
    expected=len(movers)-int(blocked)
    ok=bool(identity_ok and len(first)==len(truth)==len(confirmations)==expected and
            all(k in truth and f>=truth[k] for k,f in first.items()) and
            all(e['sdk']-e['first_sdk']>=4 and e['capture_ns']-e['first_capture_ns']>=250_000_000 for e in confirmations)
            and (not group if blocked else len(group)==1 and group[0]>=max(e['sdk'] for e in confirmations)))
    report.update(n=24,moving=len(movers),blocked=blocked,simulated_ack_at_frame=begin,truth_first=truth,
                  first=first,group=group,retained_ids=len(roster),wrong_ids=sorted(bad_ids),
                  all_ids_verified=identity_ok,passed=ok,p95_ms=float(np.percentile(latencies,95)),
                  actual_feed_fps=(len(source_ns)-1)*1e9/(source_ns[-1]-source_ns[0]))
    (out/'report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
    print(out.name,ok,trial.status,begin,first,group,flush=True)
    return ok


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('out',type=Path)
    args=parser.parse_args();args.out.mkdir(parents=True,exist_ok=False);cv2.setNumThreads(2)
    outcomes=[run(args.out/name,movers,blocked) for name,movers,blocked in
              [('one',[0],False),('three',[0,8,16],False),('six',[0,4,8,12,16,22],False),
               ('six_one_short',[0,4,8,12,16,22],True)]]
    raise SystemExit(0 if all(outcomes) else 1)
