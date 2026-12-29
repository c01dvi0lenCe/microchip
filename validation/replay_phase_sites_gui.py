"""Pace archived SDK frames through the operator's actual planning observer. No device I/O."""
import argparse
import json
from pathlib import Path
from queue import Queue,Empty
from threading import Thread
import time
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from app_controller import STM32MatrixController
from controllers.live_letter_preview import LiveObserver
from dmf.vision.contracts import FramePacket,FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor
from .phase_video_cases import read_case,decoded


def replay(root_dir,name,count):
    case,rows=read_case(root_dir,name,count)
    targets=case['targets']
    q=Queue(3)
    def decode():
        try:
            for row,img in decoded(case,rows):q.put((row,img))
        finally:q.put(None)
    root=tk.Tk();root.attributes('-alpha',0)
    with patch('serial.Serial',side_effect=AssertionError('offline only')):
        a=STM32MatrixController(root,operator_only=True)
        w=a._letter_observer=LiveObserver(a,censored_cells=case['excluded'])
        desk=a.layout_desk
        try:
            a.main_notebook.select(1);root.update()
            if w.timer:root.after_cancel(w.timer);w.timer=None
            key=(a.vision_package_var.get(),a._vision_settings['device'])
            def warm():
                w.layout_model=NativeTileG4Predictor(key[0],device=key[1])
                w.layout_model_key=key
                w.layout_model.predict_batch([np.zeros((512,512,3),np.uint8)])
            w.pool.submit(warm).result()
            with Path(case['steps']).with_name('manifest.json').open(encoding='utf8') as f:manifest=json.load(f)
            routes=manifest['routes'];phase=case['phase']
            def positions(k):
                return {d:i for d,route in routes.items() if (i:=route[min(k,len(route)-1)]) is not None}
            if positions(phase)!=targets:raise ValueError('target/receipt mismatch')
            desk.plan=SimpleNamespace(routes=routes,length=manifest['global_frames'],positions_at=positions)
            desk.detecting=True;desk.visible=True;desk.shadow_active=True;desk.shadow_paused=False;desk.shadow_index=phase
            dom=('archived',rows[0]['epoch']);desk.frozen=(dom,None,None,None,desk.generation)
            a.camera_running=True
            producer=Thread(target=decode,daemon=True);producer.start()
            current=q.get(timeout=20);t0=time.perf_counter_ns()
            desk.shadow_since=t0-1;ctx=(id(desk.plan),phase,t0-1,'视觉核对')
            first=rows[0]['received_ns'];end=t0+rows[-1]['received_ns']-first+300_000_000
            reported=[];delivered={};seen=set();done=False
            decisions=[]
            refresh=desk.refresh
            def watch_decision():
                active=desk.shadow_active
                refresh()
                if active and not desk.shadow_active:
                    decisions.append(dict(status=a.open_loop_status_var.get(),sdk=max(delivered,default=None)))
            desk.refresh=watch_decision
            observe=desk.observation
            def on_result(domain,sdk,stamp,now,sites,rect):
                delivered[sdk]=round((time.perf_counter_ns()-stamp)/1e6,2)
                sites={i:v for i,v in sites.items() if i not in case['excluded']}
                return observe(domain,sdk,stamp,now,sites,rect)
            desk.observation=on_result
            w.tick()
            while time.perf_counter_ns()<end or not done:
                now=time.perf_counter_ns()
                while current is not None and now>=t0+current[0]['received_ns']-first:
                    row,img=current;stamp=t0+row['received_ns']-first
                    a._latest_camera_packet=FramePacket(dom[0],row['avi'],0,'replay',img,
                        FrameTiming(capture_frame_id=row['sdk'],receive_perf_counter_ns=stamp,capture_epoch=dom[1]))
                    current=None
                    try:
                        current=q.get_nowait()
                        done=current is None
                    except Empty:break
                if current is None and not done:
                    try:
                        current=q.get_nowait();done=current is None
                    except Empty:pass
                root.update()
                if desk.window and desk.window.rows:
                    _,_,sdk,stamp,_=desk.window.rows[-1]
                    if sdk not in seen:
                        seen.add(sdk);now=time.perf_counter_ns()
                        confirmed=w.phase_sites.ready_sites(ctx,dom,now)
                        body=w.body_review.states(ctx,dom,now)
                        reported.append(dict(sdk=sdk,age_ms=round((now-stamp)/1e6,2),confirmed=sorted(confirmed),
                                             arrived=sorted(r['b'] for r in body.values() if r['arrived']),
                                             next_contacts=sum(r['contact_confirmed'] is not None for r in body.values())))
                time.sleep(.002)
            producer.join(5)
            return dict(case=case,frame_map=rows,input=len(rows),targets=sorted(targets.values()),accepted=len(delivered),
                        max_confirmed=max((len(r['confirmed']) for r in reported),default=0),
                        max_body_arrived=max((len(r['arrived']) for r in reported),default=0),
                        p95_return_ms=round(float(np.percentile(list(delivered.values()),95)),2) if delivered else None,
                        p95_display_poll_ms=round(float(np.percentile([r['age_ms'] for r in reported],95)),2) if reported else None,
                        returned=delivered,
                        samples=reported,terminal_decisions=decisions,status=a.open_loop_status_var.get())
        finally:
            a.camera_running=False;desk.shadow_active=False;w.pool.shutdown(wait=True);a.on_close()


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('reference',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--count',type=int,default=24)
    args=p.parse_args()
    data={k:replay(args.reference,k,args.count) for k in ('CSE','ZJU')}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x',encoding='utf8') as f:json.dump(data,f,ensure_ascii=False,indent=2)
    print({k:{m:v[m] for m in ('input','accepted','max_confirmed','p95_return_ms')} for k,v in data.items()})
