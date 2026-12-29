"""Package one nominated-pair replay; the reviewed masks are comparison evidence, not GT."""
import argparse
import ast
import csv
import itertools
import json
import math
import shutil
from pathlib import Path
import cv2
import numpy as np

from validation.replay_picked_pair import read


def contact_sheet(run,ref,rows,setup,switch,out):
    frames=[10,switch,switch+1,209,210,len(rows)-1]
    journal=[r for r in read(run/'worker'/'regions.csv') if int(r['frame_id']) in frames]
    video=json.loads((ref/'summary.json').read_text(encoding='utf8'))['video']
    v=cv2.VideoCapture(video);tiles=[]
    try:
        for i in frames:
            assert v.set(cv2.CAP_PROP_POS_FRAMES,i)
            ok,img=v.read();assert ok and round(v.get(cv2.CAP_PROP_POS_FRAMES))==i+1
            x,y,r,b=setup['review_crop_xyxy'];img=img[y:b,x:r].copy()
            accepted=ast.literal_eval(rows[i]['task_xy'])
            for obs in (o for o in journal if int(o['frame_id'])==i):
                l,t,w,h=json.loads(obs['roi'])
                cv2.rectangle(img,(l-x,t-y),(l+w-x-1,t+h-y-1),(190,145,55),3)
                parts=json.loads(obs['components'])
                chosen={tuple(p['bbox_xywh']) for p in parts if any(math.dist(z,p['centroid_px'])<.001 for z in accepted)}
                mask=cv2.imdecode(np.fromfile(run/'worker'/obs['mask_path'],np.uint8),0)
                cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE,offset=(l,t))
                for c in cs:
                    if cv2.boundingRect(c) in chosen:cv2.drawContours(img,[c],-1,(45,220,76),3,offset=(-x,-y))
            thumb=cv2.resize(img,(310,450),interpolation=cv2.INTER_AREA)
            band=np.full((34,310,3),250,np.uint8)
            cv2.putText(band,f"F{i} | {float(rows[i]['seconds']):.3f} s | {rows[i]['phase']}",(8,24),0,.62,(30,30,30),1,16)
            tiles.append(np.vstack([band,thumb]))
    finally:v.release()
    cv2.imencode('.png',np.vstack([cv2.hconcat(tiles[:3]),cv2.hconcat(tiles[3:])]))[1].tofile(out/'01_tracking.png')


def audit(ref,run,pace,out):
    def load(p):return json.loads(p.read_text(encoding='utf8'))
    baseline=load(ref/'pair_review.json');result=load(run/'summary.json');paced=load(pace/'summary.json')
    rows=read(run/'frames.csv');review=read(ref/'offline_frames.csv')
    picked=load(run/'setup.json')
    assert len(rows)==len(review)==result['original_frames']
    audit_rows=[]
    for r,b in zip(rows,review,strict=True):
        assert (r['avi'],r['sdk'])==(b['avi'],b['sdk'])
        obs=ast.literal_eval(r['task_xy'])
        reference=[p for p,a in zip(json.loads(b['xy_full_px']),json.loads(b['areas_px']),strict=True)
                   if a>=baseline['offline_size_floor']]
        warmup=r['avi']=='0' and r['state']=='candidate+candidate'
        same_count=len(obs)==len(reference)
        delta=min(max(math.dist(p,q) for p,q in zip(obs,order)) for order in itertools.permutations(reference)) if same_count else None
        audit_rows.append(dict(avi=r['avi'],sdk=r['sdk'],phase=r['phase'],state=r['state'],task_count=len(obs),
            review_count=len(reference),warmup=warmup,centroid_difference_px=delta,
            matches_review=warmup or (same_count and delta<.35*picked['pitch_px'])))
    check=result['frame210'];joint=paced['phases']['joint']
    checks=dict(all_source_frames=len(rows)==result['frames'],single_auto_switch=len(result['switches'])==1,
                bystander_excluded=result['third_located']==len(rows) and result['third_intersects']==0,
                match_review=all(r['matches_review'] for r in audit_rows),
                frame_210_observed_without_completion=check['phase']=='joint' and check['state']=='one_contour'
                    and result['verified_mix_events']==0 and result['journal_mix_observations']==sum(r['phase']=='joint' for r in rows),
                paced_switched_without_completion=len(paced['switch_frames'])==1 and paced['false_mixing_outputs']==0,
                paced_repeated_joint_timing_windows=joint['disjoint_timing_windows']>=2)
    out.mkdir(parents=True,exist_ok=False)
    for src,name in [(ref/'junction_native.png','02_native_contact.png'),
                     (run/'frames.csv','frames.csv'),(run/'summary.json','sequential.json'),(pace/'summary.json','paced.json'),
                     (pace/'returns.json','paced_returns.json'),(run/'setup.json','first_frame_clicks.json')]:
        shutil.copyfile(src,out/name)
    if result['switches']:contact_sheet(run,ref,rows,picked,result['switches'][0],out)
    with (out/'comparison.csv').open('x',newline='',encoding='utf-8-sig') as f:
        wr=csv.DictWriter(f,fieldnames=audit_rows[0]);wr.writeheader();wr.writerows(audit_rows)
    mx=max(r['centroid_difference_px'] for r in audit_rows if r['centroid_difference_px'] is not None)
    summary=dict(passed=all(checks.values()),checks=checks,comparison_max_centroid_delta_px=mx,
        comparison_scope='prior reviewed offline G4 output; not independently annotated ground truth',
        frame_numbers='zero-based',sequential_directory=str(run.resolve()),paced_directory=str(pace.resolve()),
        physical_closed_loop_verified=False,chemical_homogeneity_verified=False)
    (out/'acceptance.json').write_text(json.dumps(summary,indent=2,ensure_ascii=False),encoding='utf8')
    print(json.dumps(summary,ensure_ascii=True))
    return summary['passed']


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ('ref','run','pace','out'):p.add_argument(arg,type=Path)
    raise SystemExit(0 if audit(**vars(p.parse_args())) else 1)
