"""Replay full frames without a target list; compare separately with matched live evidence."""
import argparse
import csv
import json
import time
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.live_array_sites import AGE_NS, CLEAR, PITCH, PRESENT, RULE_VERSION, SPANNING, UNKNOWN, Window, measure, rectify


def rows(p):
    with p.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def stats(v):
    if not len(v):
        return {}
    return {str(q):round(float(np.percentile(v, q)), 2) for q in (50, 95, 99, 100)}


def save_review(out, i, rect, seen, spanning):
    pitch=32
    base=cv2.resize(rect[3*PITCH:23*PITCH,3*PITCH:23*PITCH],(20*pitch,20*pitch))
    def view(mark):
        tile=base.copy()
        if mark:
            for ids,color in ((seen,(255,235,80)),(spanning,(75,195,255))):
                for k in ids:
                    r,c=divmod(k-1,20)
                    cv2.rectangle(tile,(c*pitch+1,r*pitch+1),((c+1)*pitch-2,(r+1)*pitch-2),color,1)
        panel=cv2.copyMakeBorder(tile,28,0,58,0,cv2.BORDER_CONSTANT,value=(244,244,244))
        for j in range(20):
            cv2.putText(panel,str(j+1),(61+j*pitch,21),0,.43,(40,40,40),1,cv2.LINE_AA)
            cv2.putText(panel,str(1+j*20),(5,49+j*pitch),0,.46,(40,40,40),1,cv2.LINE_AA)
        return panel
    image=np.hstack([view(False),view(True)])
    cv2.imencode('.jpg',image,[cv2.IMWRITE_JPEG_QUALITY,93])[1].tofile(str(out/f'frame_{i:04}.jpg'))


def paced_window(video,start,count):
    """Exercise the real Tk latest-frame worker with 400 sites, not real hardware."""
    import threading
    import tkinter as tk
    from types import SimpleNamespace
    from queue import Queue,Empty
    from controllers.live_letter_preview import LiveObserver

    stamps=rows(video.with_suffix('.timestamps.csv'))[start:start+count]
    assert len(stamps)==count and count>=5
    rx=[int(r['host_receive_perf_counter_ns']) for r in stamps]
    cap=cv2.VideoCapture(str(video));cap.set(cv2.CAP_PROP_POS_FRAMES,start)
    ok,first=cap.read();assert ok
    root=tk.Tk();root.withdraw()
    a=SimpleNamespace(root=root,camera_running=True,is_simulation_mode=lambda:False,_latest_camera_packet=None,_timed_mix=None,
                      open_loop_live_status_var=tk.StringVar(root),_open_loop_journal=None)
    w=LiveObserver(a)
    w.open_core();w.core_panel.win.withdraw()
    evidence=w.core_panel.evidence
    q=Queue(1);errs=[];base=time.perf_counter_ns()
    due=[base+n-rx[0] for n in rx]
    def feed():
        try:
            for k,stamp in enumerate(due):
                if k==0:im=first
                else:
                    ok,im=cap.read()
                    if not ok:raise IOError(f'AVI read failed at {start+k}')
                time.sleep(max(0,(stamp-time.perf_counter_ns())/1e9))
                p=SimpleNamespace(video_id='offline',image_bgr=im,timing=SimpleNamespace(
                    capture_epoch=int(stamps[k]['capture_epoch']),capture_frame_id=int(stamps[k]['sdk_frame_number']),
                    receive_perf_counter_ns=stamp))
                try:q.get_nowait()
                except Empty:pass
                q.put_nowait(p)
        except Exception as exc:errs.append(repr(exc))
    thread=threading.Thread(target=feed);thread.start()
    accepted=[];ages=[];length=0;longest=0;counts=[]
    try:
        w.tick()
        while thread.is_alive() or time.perf_counter_ns()<due[-1]+AGE_NS+50_000_000 or not q.empty():
            try:a._latest_camera_packet=q.get_nowait()
            except Empty:pass
            root.update()
            if evidence.rows:
                _,_,frame,stamp,observed=evidence.rows[-1]
                if not accepted or frame!=accepted[-1]:
                    length=length+1 if accepted and frame==accepted[-1]+1 else 1
                    longest=max(longest,length);accepted.append(frame)
                    ages.append((time.perf_counter_ns()-stamp)/1e6)
                    counts.append(sum(v==PRESENT for v in observed.values()))
            time.sleep(.002)
    finally:
        thread.join();cap.release();w.shutdown();root.destroy()
    if errs:raise RuntimeError(errs)
    return dict(source=str(video),avi_start=start,source_count=count,accepted_count=len(accepted),
                accepted_per_second=round(len(accepted)/((rx[-1]-rx[0])*count/(count-1)/1e9),2),
                accepted_sdk_frames=accepted,result_age_ms=stats(ages),max_consecutive=longest,
                observed_cell_counts=counts,hardware_io=False,recording_concurrent=False,
                timing='Tk replay, 400 core cells; age since mapped original host receive time, includes file delivery delay')


def audit(video,run,out):
    out.mkdir(parents=True,exist_ok=False)
    ts=rows(video.with_suffix('.timestamps.csv'))
    rec=json.loads(video.with_suffix('.recording.json').read_text(encoding='utf8'))
    steps=rows(run/'steps.csv')
    last=max(int(s['phase']) for s in steps)
    targets={int(v) for v in json.loads(next(s for s in reversed(steps) if int(s['phase'])==last)['positions']).values()}
    live=rows(run/'实时位置核对.csv')
    lookup={(int(s['capture_epoch']),int(s['sdk_frame_number'])):j for j,s in enumerate(ts)}
    live_frame={}
    for r in live:
        key=int(r['sdk_epoch']),int(r['sdk_frame'])
        j=lookup[key]
        assert ts[j]['host_receive_perf_counter_ns']==r['receive_perf_ns'] and j not in live_frame
        live_frame[j]=r
    assert live_frame
    live_age=[(int(r['evaluated_perf_ns'])-int(r['receive_perf_ns']))/1e6 for r in live]
    live_last=[r for r in live if int(r['phase'])==last]
    age_span=(int(live[-1]['receive_perf_ns'])-int(live[0]['receive_perf_ns']))/1e9
    ages=np.asarray(live_age)
    final_live=[sum(v==PRESENT for v in json.loads(r['stable_positions']).values()) for r in live_last]
    tracked=set(range(1,401)); window=Window()
    timing=[]; read_times=[]; total_times=[]; fails=Counter(); parity=Counter()
    count=len(ts)
    sample={0,round(count*.42),round(count*.68),max(j for j,r in live_frame.items() if int(r['phase'])==last),count-1}
    final={}; last_rows=[]
    cap=cv2.VideoCapture(str(video))
    assert cap.isOpened() and round(cap.get(cv2.CAP_PROP_FRAME_COUNT))==count
    try:
        with (out/'全阵列逐帧.jsonl').open('x',encoding='utf8') as stream:
            for i,s in enumerate(ts):
                a=time.perf_counter_ns(); ok,im=cap.read(); b=time.perf_counter_ns()
                if not ok:raise ValueError(f'AVI cannot decode frame {i}')
                err=''
                try:
                    rect=rectify(im)
                    _,sites=measure(rect,tracked)
                except ValueError as exc:
                    err=str(exc);fails[err]+=1;sites={};rect=None
                seen=sorted(j for j,v in sites.items() if v==PRESENT)
                spanning=sorted(j for j,v in sites.items() if v==SPANNING)
                unknown=sorted(j for j,v in sites.items() if v==UNKNOWN)
                c=time.perf_counter_ns();dt=(c-b)/1e6
                capture=int(s['host_receive_perf_counter_ns']);epoch=int(s['capture_epoch']);sdk=int(s['sdk_frame_number'])
                window.add('blind_core',epoch,sdk,capture,capture+c-b,sites)
                stable=sorted(k for k,v in window.stable().items() if v==PRESENT)
                output=dict(avi=i,sdk=sdk,epoch=epoch,received_ns=capture,present=seen,spanning=spanning,
                            unknown=unknown,stable=stable,vision_ms=round(dt,3),error=err)
                stream.write(json.dumps(output,ensure_ascii=False)+'\n')
                timing.append(dt);read_times.append((b-a)/1e6);total_times.append((c-a)/1e6)
                if i in live_frame:
                    for k,v in json.loads(live_frame[i]['observed_positions']).items():
                        if int(k) in tracked:
                            parity['compared']+=1
                            parity['agreement']+=int(sites.get(int(k))==v)
                if rect is not None and i in sample:save_review(out,i,rect,seen,spanning)
                if i>=count-8:last_rows.append(seen)
                if i==count-1:final=output
                if (i+1)%400==0:print(video.stem,i+1,'/',count,flush=True)
        assert not cap.read()[0]
    finally:cap.release()
    seen=set(final['present'])
    outdata=dict(video=str(video),run=str(run),rule=RULE_VERSION,recording=rec['continuity'],decoded=count,
        live=dict(rows=len(live),recorded_phase_span=[int(live[0]['phase']),int(live[-1]['phase'])],
                  exact_avi_timestamp_matches=len(live_frame),age_ms=stats(ages),
                  effective_logged_fps=round((len(live)-1)/age_span,2),covered_frames=max(live_frame)-min(live_frame)+1,
                  gap_ms=stats(np.diff([int(r['receive_perf_ns']) for r in live])/1e6),
                  within_250ms=int(np.sum(ages<=AGE_NS/1e6)),last_phase=last,final_phase_rows=len(live_last),
                  final_phase_best_stable_count=max(final_live,default=0),
                  final_phase_last_stable_count=final_live[-1] if final_live else None,scope='only logged fresh hold observations'),
        blind=dict(vision_ms=stats(timing),decode_ms=stats(read_times),decode_plus_vision_ms=stats(total_times),
                   speed_vision_fps=round(1000/float(np.mean(timing)),2),
                   speed_with_decode_fps=round(1000/float(np.mean(total_times)),2),
                   vision_within_125ms=sum(x<=125 for x in timing),failures=dict(fails),live_cell_agreement=dict(parity),
                   final_detected=sorted(seen),final_stable=final['stable'],last_eight_identical=all(set(r)==seen for r in last_rows),
                   final_plan_match=sorted(seen&targets),plan_only=sorted(targets-seen),detected_only=sorted(seen-targets)),
        note='Planned cells and hardware acknowledgements are not ground truth. Replay time is not camera-to-GUI age.')
    (out/'summary.json').write_text(json.dumps(outdata,ensure_ascii=False,indent=2),encoding='utf8')
    print(video.stem,'complete',out,flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('video',type=Path);p.add_argument('run',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--pace',type=int,help='first AVI frame of a paced all-core Tk replay')
    p.add_argument('--frames',type=int,default=80)
    a=p.parse_args()
    if a.pace is None:audit(a.video,a.run,a.output)
    else:
        result=paced_window(a.video,a.pace,a.frames)
        (a.output/'paced.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
        print(result['accepted_count'],result['result_age_ms'],flush=True)
