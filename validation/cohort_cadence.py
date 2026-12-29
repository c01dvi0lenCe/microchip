"""Read-only simulation of production reservation and optical cohort selection at 8 fps.

Uses black disks and deterministic segmentation, not G4 or a camera. Ground truth
is available to the renderer and scorer only, never to the tracker.
"""
import argparse
import csv
import json
import time
from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from pathlib import Path

import cv2
import numpy as np

from dmf.planning.scheduler import schedule_multi_paths
from dmf.layout import electrode_id
from dmf.experiment.config import load_config
from dmf.vision.move_review import OpticalMoveReview
from dmf.vision.auto_detector import AutoMoveDetector
from dmf.vision.contracts import FramePacket, FrameTiming


FPS, FRAMES = 8, 80
BEGIN, SETTLED = 16, 48


class DiskSegmenter:
    device = 'synthetic'
    batch_size = 1
    manifest = {}

    def predict_batch(self, images):
        return [np.uint8(im[:, :, 2] < 18) * 255 for im in images]


def make_scene(n, movers):
    cells = [(2+5*r, 1+3*c) for r in range(4) for c in range(6)][:n]
    paths = [[(r,c),(r,c+1)] if i in movers else [(r,c)] for i,(r,c) in enumerate(cells)]
    schedules = schedule_multi_paths(paths)
    if schedules != paths:
        raise ValueError('test requires all requested one-cell moves in the same reservation step')
    pixel = lambda cell: (210+20*cell[1], 150+20*cell[0])
    starts = np.array([pixel(path[0]) for path in schedules])
    ends = np.array([pixel(path[-1]) for path in schedules])
    board = np.full((680,840,3),190,np.uint8)
    cv2.rectangle(board,(200,140),(600,540),(53,85,137),-1)
    for p in range(0,401,20):
        cv2.line(board,(200+p,140),(200+p,540),(68,99,155),1)
        cv2.line(board,(200,140+p),(600,140+p),(68,99,155),1)
    return schedules, starts, ends, board


def streak(rows, predicate):
    longest = windows = count = 0
    previous = None
    window = []
    for r in rows:
        if not predicate(r):
            previous = None
            count = 0
            window.clear()
            continue
        if (previous is None or r['sdk'] != previous['sdk']+1 or
                not 0 < r['received_ns']-previous['received_ns'] <= 180_000_000):
            count = 0
            window.clear()
        count += 1
        longest = max(longest,count)
        window.append(r['received_ns'])
        if len(window) >= 5 and window[-1]-window[0] >= 250_000_000:
            windows += 1
            window.clear()
        previous = r
    return longest, windows


def write_rows(path, rows):
    with path.open('x', encoding='utf-8-sig', newline='') as out:
        w = csv.DictWriter(out, fieldnames=rows[0].keys())
        w.writeheader()
        w.writerows(rows)


def run_case(out, n, movers):
    schedules, starts, ends, board = make_scene(n,movers)
    out.mkdir()
    state=load_config(Path(__file__).resolve().parents[1]/'configs/chapter2_experiment.yaml')['state']
    steps=[(electrode_id(*schedules[i][0]),electrode_id(*schedules[i][-1])) for i in sorted(movers)]
    review=OpticalMoveReview([(200,140),(600,140),(600,540),(200,540)],steps,state)
    worker = AutoMoveDetector(DiskSegmenter,out/'tracker',clock_policy='live',save_masks=False,
                              optical_step_review=review)
    ids, timeline, truth, receipts = {}, [], {}, []
    def collect():
        view = worker.poll_view()
        if not view:return
        group, states = view
        p = group[0].packet
        sdk = p.capture_identity
        age = (time.perf_counter_ns()-p.timing.receive_perf_counter_ns)/1e6
        for r in group:
            if r.packet is not p:raise AssertionError('mixed source frames')
            rid = r.region_id
            part = r.components[0] if len(r.components)==1 else r.preview_candidate
            pt = None if part is None else np.asarray(part['centroid_px'])
            if sdk < BEGIN and rid not in ids and pt is not None:
                matches = np.flatnonzero(np.linalg.norm(starts-pt,axis=1)<2)
                if len(matches)==1 and int(matches[0]) not in ids.values():
                    ids[rid] = int(matches[0])
            idx = ids.get(rid)
            correct = (idx is not None and pt is not None and states[rid]=='following'
                       and r.data_valid and 0<=age<=250 and np.linalg.norm(truth[sdk][idx]-pt)<2)
            # Only score a settled target when the measured body fits entirely in
            # that cell. This is a timing opportunity, not an electrical decision.
            on_target = False
            if correct and idx in movers and sdk>=SETTLED:
                x,y,w,h=part['bbox_xywh'];u,v=ends[idx]
                on_target = bool(u-10<=x and x+w<=u+10 and v-10<=y and y+h<=v+10)
            timeline.append(dict(sdk=sdk,received_ns=p.timing.receive_perf_counter_ns,
                id=rid,truth_id=idx+1 if idx is not None else '',moving_task=idx in movers,
                state=states[rid],whole_scene=r.scene_complete,age_ms=round(age,3),
                priority=r.motion_priority,correct_fresh=bool(correct),settled_target=on_target,
                wrong_id=bool(idx is not None and states[rid]=='following' and pt is not None
                              and np.linalg.norm(truth[sdk][idx]-pt)>=2)))
    try:
        deadline=time.perf_counter()+5
        while not worker.ready:
            if worker.error or time.perf_counter()>deadline:raise RuntimeError(worker.error or 'loading timed out')
            time.sleep(.002)
        start = time.perf_counter()
        for i in range(FRAMES):
            while time.perf_counter()<start+i/FPS:
                collect();time.sleep(.002)
            t=np.clip((i-BEGIN)/(SETTLED-BEGIN),0,1)
            truth[i]=np.rint((1-t)*starts+t*ends).astype(int)
            im=board.copy()
            for xy in truth[i]:cv2.circle(im,tuple(xy),8,(4,4,4),-1)
            im.flags.writeable=False
            ns=time.perf_counter_ns();receipts.append(ns)
            packet=FramePacket('simulation',i,i/FPS,'simulated_8fps',im,
                FrameTiming(i,time.monotonic_ns(),ns,capture_epoch=1,clock_domain='host_monotonic'))
            if not worker.submit(packet):raise RuntimeError(worker.error or 'simulation frame refused')
            collect()
        deadline=time.perf_counter()+2
        while worker.processed_generation<worker.generation:
            if worker.error or time.perf_counter()>deadline:raise RuntimeError(worker.error or 'drain timed out')
            collect();time.sleep(.002)
        collect()
    finally:
        worker.finish();worker.worker.join()
    if worker.error or worker.log.error:raise RuntimeError(worker.error or worker.log.error)
    if len(ids)!=n:raise ValueError(f'only {len(ids)}/{n} stable baseline matches; cannot score all identities')
    by_id=defaultdict(list)
    for row in timeline:by_id[row['id']].append(row)
    per_drop=[]
    for rid,idx in sorted(ids.items(),key=lambda pair:pair[1]):
        rows=by_id[rid]
        visit=[rows[0]]+[b for a,b in pairwise(rows) if b['sdk']!=a['sdk']+1]
        intervals=[b['sdk']-a['sdk'] for a,b in pairwise(visit)]
        gaps=[b['sdk']-a['sdk'] for a,b in pairwise(rows)]
        valid=[r for r in rows if r['correct_fresh']]
        confirmed_gaps=[b['sdk']-a['sdk'] for a,b in pairwise(valid)]
        target_streak,windows=streak(rows,lambda r:r['settled_target'])
        per_drop.append(dict(id=rid,truth_id=idx+1,moving_task=idx in movers,
            priority_frames=sum(r['priority'] for r in rows),wrong_id_frames=sum(r['wrong_id'] for r in rows),
            retained=rid in worker.field_state.tracks and any(r['correct_fresh'] and r['sdk']>=SETTLED for r in rows)
            and not any(r['wrong_id'] for r in rows),
            reconfirmations=sum(r['state']=='reconfirm' for r in rows),
            observations=len(rows),confirmed=len(valid),first_sdk=rows[0]['sdk'],
            typical_visit_start_period_s=float(np.median(intervals)/FPS) if intervals else None,
            max_observation_gap_s=max(gaps,default=0)/FPS,
            max_confirmed_gap_s=max(confirmed_gaps)/FPS if confirmed_gaps else None,
            max_observed_consecutive=streak(rows,lambda r:True)[0],
            max_named_consecutive=streak(rows,lambda r:r['correct_fresh'])[0],
            settled_target_streak=target_streak,settled_target_windows=windows))
    write_rows(out/'observations.csv',timeline)
    write_rows(out/'per_drop.csv',per_drop)
    active=[r for r in per_drop if r['moving_task']]
    passive=[r for r in per_drop if not r['moving_task']]
    # Independently check the event against simulated occupancy; truth is not in the recognizer.
    proposals=list(review.proposals.values())
    for event in proposals:
        idx=ids.get(event['id']);rows=by_id[event['id']]
        window=[r for r in rows if event['first_sdk']<=r['sdk']<=event['last_sdk']]
        event['independently_supported']=bool(idx in movers and
            len(window)==event['last_sdk']-event['first_sdk']+1 and len(window)>=5 and
            all(r['correct_fresh'] and np.all(np.abs(truth[r['sdk']][idx]-ends[idx])+8<10)
                for r in window))
    result=dict(n=n,moving=len(movers),source_frames=FRAMES,returned_source_frames=len({r['sdk'] for r in timeline}),
        actual_feed_fps=(FRAMES-1)*1e9/(receipts[-1]-receipts[0]),whole_scene_frames=len({
            r['sdk'] for r in timeline if r['whole_scene']}),identity_count=len(ids),
        optical_would_advance=proposals,eligible_optical_proposals=sum(p['independently_supported'] for p in proposals),
        stationary_retained=sum(r['retained'] for r in passive),stationary_count=len(passive),
        extra_ids=sorted(set(by_id)-set(ids)),retired_initial_ids=sorted(set(ids)-set(worker.field_state.tracks)),
        scheduled_paths=schedules,per_drop=per_drop,active_with_target_windows=sum(
            bool(r['settled_target_windows']) for r in active),
        control_output=False,scope='8 fps simulated images, production scheduler/tracker, synthetic masks; no hardware, ACK, AVI or G4')
    result['pass_requested_case']=(result['active_with_target_windows']==len(movers)
        and len(proposals)==result['eligible_optical_proposals']==len(movers)
        and result['stationary_retained']==len(passive) and not result['extra_ids']
        and not result['retired_initial_ids'] and not any(r['wrong_id_frames'] for r in per_drop))
    (out/'report.json').write_text(json.dumps(result,indent=2),encoding='utf8')
    print(out.name, 'received:',result['returned_source_frames'],
          'movers with target windows:',result['active_with_target_windows'],'/',len(active),flush=True)
    return result['pass_requested_case']


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,default=Path('results/cohort_cadence')/datetime.now().strftime('%Y%m%d_%H%M%S'))
    args=parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=False)
    cv2.setNumThreads(2)
    outcomes=[]
    for label,n,moving in [('one_of_24',24,{23}),('three_of_24',24,{2,13,23}),
                           ('six_of_24',24,{0,5,9,13,18,23})]:
        outcomes.append(run_case(args.out/label,n,moving))
    print(args.out.resolve())
    raise SystemExit(0 if all(outcomes) else 1)
