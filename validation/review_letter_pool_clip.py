"""Audit actual saved camera frames using the GUI's read-only pool and position rules."""
import argparse
import csv
import json
import time
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

from controllers.cse_simulation import build_letter
from dmf.vision.live_array_sites import POOLS,PRESENT,RULE_VERSION,Window,measure,rectify


def review(video,start=0,limit=None):
    with video.with_suffix('.timestamps.csv').open(encoding='utf-8-sig',newline='') as f:
        rows=list(csv.DictReader(f))
    cap=cv2.VideoCapture(str(video))
    if not cap.isOpened():raise ValueError('Unreadable video')
    window=Window();counts={i:Counter() for i in POOLS};stable=Counter();times=[]
    first=None;core_counts=Counter();total=0
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES,start)
        for j,row in enumerate(rows[start:None if limit is None else start+limit]):
            ok,frame=cap.read()
            if not ok:raise ValueError('Missing video frame')
            tick=time.perf_counter_ns();rect=rectify(frame)
            pools,sites=measure(rect,range(1,401));times.append((time.perf_counter_ns()-tick)/1e6)
            for i,v in pools.items():counts[i][v]+=1
            core_counts[sum(v==PRESENT for v in sites.values())]+=1
            ns=int(row['host_receive_perf_counter_ns'])
            window.add('pool_audit',int(row['capture_epoch']),int(row['sdk_frame_number']),ns,ns,pools)
            s=window.stable()
            if len(s)==len(POOLS):
                stable[tuple(i for i in POOLS if s[i]==PRESENT)]+=1
                if first is None:first=j+start
            total+=1
    finally:cap.release()
    out=dict(source=str(video),source_start=start,decoded=total,rule=RULE_VERSION,counts=counts,
        complete_five_frame_windows={','.join(map(str,k)):v for k,v in stable.items()},
        first_stable_avi_index=first,core_visible_count_histogram=core_counts,
        offline_work_ms_p95=round(float(np.percentile(times,95)),2),hardware_output=False)
    if len(stable)==1:
        plan=build_letter(next(iter(stable)),'CSE')
        out['cse_preview']=dict(drops=len(plan.routes),steps=plan.length-1,
            supply_demand=dict(Counter(p[0] for p in plan.pulls.values())))
    return out


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('video',type=Path)
    p.add_argument('--start',type=int,default=0);p.add_argument('--limit',type=int)
    p.add_argument('--out',type=Path)
    a=p.parse_args();report=json.dumps(review(a.video,a.start,a.limit),ensure_ascii=False,indent=2)
    if a.out:
        a.out.parent.mkdir(parents=True,exist_ok=True);a.out.write_text(report,encoding='utf8')
    print(report)
