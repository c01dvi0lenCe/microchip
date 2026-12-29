"""Read-only review of a recorded move and concurrent holds; never drives a camera or AM."""
import argparse
import csv
import json
import time
from pathlib import Path

import cv2
import numpy as np

from dmf.experiment.config import load_config
from dmf.experiment.evidence import EvidenceWindow
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.whole_chip_geometry import Tile, extract_tile, plan_tiles, stitch_core


def read_csv(path):
    with path.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def write_csv(path, rows):
    with path.open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def cell_box(eid, grid):
    row, col = divmod(eid-1, 20)
    r0, c0 = divmod(grid['anchor_id']-1, 20)
    p = grid['pitch_px']
    return (grid['anchor_xy'][0]+(col-c0)*p, grid['anchor_xy'][1]+(row-r0)*p, p, p)


def watch_boxes(tasks, grid):
    boxes = []
    for task in tasks:
        s, t = (cell_box(task[k], grid) for k in ('source','target'))
        pad = grid['margin_px']
        x, y = min(s[0],t[0])-pad, min(s[1],t[1])-pad
        boxes.append((x,y,max(s[0],t[0])+s[2]+pad-x,max(s[1],t[1])+s[3]+pad-y))
    return boxes


def measure(mask, roi, s, t, cfg):
    count, labels, stats, centers = cv2.connectedComponentsWithStats(mask, connectivity=8)
    bodies = [k for k in range(1,count) if stats[k,4]>=cfg['min_area_px']]
    if len(bodies)!=1:
        return dict(reason='missing_or_ambiguous', candidate=False, eta_target=None, eta_source=None,
                    x=None,y=None,source_px=None,area_px=None)
    k=bodies[0]; area=int(stats[k,4]); x,y=centers[k]+np.array(roi[:2])
    def intersection(box):
        a,b,w,h=box; a-=roi[0];b-=roi[1]
        return int(np.count_nonzero(labels[b:b+h,a:a+w]==k))
    src, tgt=intersection(s),intersection(t)
    a,b,w,h=stats[k,:4]
    edge=a==0 or b==0 or a+w==roi[2] or b+h==roi[3]
    inside=t[0]<=x<t[0]+t[2] and t[1]<=y<t[1]+t[3]
    adequate=(s==t or (tgt/area>=cfg['eta_arr'] and src/area<=cfg['eta_release']))
    good=bool(not edge and inside and adequate and area<=cfg['max_area_px'])
    return dict(reason=('candidate' if good else 'clipped_mask' if edge else 'outside_target' if not inside else 'coverage_or_area'),candidate=good,
                eta_target=tgt/area,eta_source=src/area,x=float(x),y=float(y),source_px=src,area_px=area)


def run(video, setup, out):
    cv2.setNumThreads(2)
    spec=json.loads(setup.read_text(encoding='utf-8')); grid=spec['review_grid'];tasks=spec['tasks']
    if video.name!=spec['video'] or not tasks:raise ValueError('wrong video or no tasks')
    cfg=load_config(Path(__file__).resolve().parents[1]/'configs/chapter2_experiment.yaml')['state']
    stamps=read_csv(video.with_suffix('.timestamps.csv'));electrodes=read_csv(video.with_suffix('.electrodes.csv'))
    frame_states=read_csv(video.with_suffix('.frame_electrodes.csv'))
    acks=[r for r in electrodes if r['event']=='applied']
    event=next(r for r in acks if int(r['sequence'])==spec['sequence'])
    expected={str(e):v for t in tasks if t['source']!=t['target'] for e,v in [(t['source'],0),(t['target'],1)]}
    if json.loads(event['changes'])!=expected:raise ValueError('APPLIED delta does not match study step')
    start=int(event['host_perf_counter_ns']);end=next(int(r['host_perf_counter_ns']) for r in acks if int(r['host_perf_counter_ns'])>start)
    indices=[i for i,r in enumerate(stamps) if start-300_000_000<=int(r['host_receive_perf_counter_ns'])<end]
    if not indices:raise ValueError('empty step')
    rois=watch_boxes(tasks,grid)
    for n,(x,y,w,h) in enumerate(rois):
        for a,b,c,d in rois[:n]:
            if min(x+w,a+c)>max(x,a) and min(y+h,b+d)>max(y,b):
                raise ValueError('overlapping observations cannot establish separate task identities')
    windows=[EvidenceWindow(cfg['arrival_frames'],cfg['arrival_duration_s'],.18,
                cfg['arrival_max_centroid_span_mm'],cfg['arrival_max_coverage_span']) for _ in tasks]
    model=NativeTileG4Predictor('models/g4_unet',batch_size=1)
    model.predict_batch([np.full((512,512,3),255,np.uint8)])
    out.mkdir(parents=True,exist_ok=False)
    (out/'setup.json').write_text(json.dumps(spec,indent=2),encoding='utf-8')
    cap=cv2.VideoCapture(str(video))
    rows=[];frames=[]
    try:
        if not cap.isOpened() or not cap.set(cv2.CAP_PROP_POS_FRAMES,indices[0]):raise ValueError('cannot seek')
        for i in indices:
            ok,image=cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1:raise ValueError('frame mismatch')
            stamp=stamps[i];state=frame_states[i]
            if int(stamp['video_frame_index'])!=i or int(state['video_frame_index'])!=i or state['host_receive_perf_counter_ns']!=stamp['host_receive_perf_counter_ns']:
                raise ValueError('sidecar alignment mismatch')
            ns=int(stamp['host_receive_perf_counter_ns']);sdk=int(stamp['sdk_frame_number'])
            active=set(json.loads(state['confirmed_active_ids']));after=ns>start
            valid_step=(after and state['state_status']=='confirmed' and not json.loads(state['pending_request_ids'])
                        and all(t['target'] in active and (t['source']==t['target'] or t['source'] not in active) for t in tasks))
            observations=[];record=[];begin=time.perf_counter()
            for task,roi in zip(tasks,rois):
                x,y,w,h=roi;mask=np.zeros((h,w),np.uint8)
                for tile in plan_tiles(image.shape,roi):
                    pred=model.predict_batch([extract_tile(image,tile)])[0]
                    stitch_core(mask,pred,Tile(tile.core_x-x,tile.core_y-y,tile.core_w,tile.core_h))
                m=measure(mask,roi,cell_box(task['source'],grid),cell_box(task['target'],grid),cfg)
                observations.append(m);record.append((mask,image[y:y+h,x:x+w]))
            cost_ms=(time.perf_counter()-begin)*1000
            eligible=valid_step and all(m['candidate'] for m in observations)
            flags=[]
            for j,(task,m) in enumerate(zip(tasks,observations)):
                xy=None if m['x'] is None else tuple(m[k]*grid['pitch_mm']/grid['pitch_px'] for k in ('x','y'))
                flags.append(windows[j].observe((stamp['capture_epoch'],spec['sequence'],task['id']),sdk,
                    ns/1e9,valid_step and m['candidate'],xy,m['eta_target']))
                rows.append(dict(avi=i,sdk=sdk,t_s=stamp['receive_relative_s'],since_ack_ms=(ns-start)/1e6,
                           task=task['id'],source=task['source'],target=task['target'],**m,stable=flags[-1]))
            frames.append(dict(avi=i,sdk=sdk,t_s=stamp['receive_relative_s'],since_ack_ms=(ns-start)/1e6,
                      confirmed_step=valid_step,all_candidates=eligible,replay_group_window=all(flags),group_compute_ms=cost_ms))
            for task,(mask,raw) in zip(tasks,record):
                dest=out/task['id'];dest.mkdir(exist_ok=True)
                for suffix,arr in [('mask',mask),('raw',raw)]:
                    cv2.imencode('.png',arr)[1].tofile(dest/f'{i:04d}_{suffix}.png')
    finally:cap.release()
    write_csv(out/'tasks.csv',rows);write_csv(out/'group.csv',frames)
    first=next((f for f in frames if f['replay_group_window']),None)
    result=dict(scope='offline local geometry approximation; no exposure/identity/live latency verification',
                control_output=False,video=str(video.resolve()),rois=rois,applied_event=event,frames=len(frames),
                weights_sha256=model.manifest['weights_sha256'],backend=model.device,settings=cfg,
                first_group_candidate=first,group_compute_ms_p50_p95=np.percentile([f['group_compute_ms'] for f in frames],[50,95]).tolist())
    (out/'summary.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps({k:result[k] for k in ('frames','rois','first_group_candidate','group_compute_ms_p50_p95')}))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for k in ('video','setup','output'):p.add_argument(k,type=Path)
    a=p.parse_args();run(a.video,a.setup,a.output)
