"""Pace recorded real frames through the read-only Tk panel. No camera/serial APIs."""
import argparse
import csv
import json
from pathlib import Path
import tempfile
import time
import tkinter as tk
from types import SimpleNamespace
from threading import Thread,Event
from queue import Empty,Queue

import cv2
import numpy as np

from controllers.live_letter_preview import LiveObserver,export_preview
from controllers.zju_global import ZjuSequence,load_plan


def run(avi,start,steps,output=None,bench_pattern=None):
    with avi.with_suffix('.timestamps.csv').open(encoding='utf-8-sig',newline='') as f:
        rows=list(csv.DictReader(f))
    recipe=load_plan()
    with steps.open(encoding='utf-8-sig',newline='') as f:
        receipts=[int(r['host_perf_counter_ns']) for r in csv.DictReader(f) if int(r['phase'])==recipe.length-1
                  and r['event'] in ('applied_confirmed','release_first_applied_confirmed')]
    if len(receipts)!=1 or not int(rows[0]['host_receive_perf_counter_ns'])<=receipts[0]<=int(rows[-1]['host_receive_perf_counter_ns']):
        raise ValueError('no matched terminal-phase receipt in the recording')
    cap=cv2.VideoCapture(str(avi))
    if not cap.isOpened() or not 0<=start<len(rows)-10:raise ValueError('invalid recording or start frame')
    cap.set(cv2.CAP_PROP_POS_FRAMES,start)
    root=tk.Tk();root.withdraw()
    with tempfile.TemporaryDirectory() as tmp:
        a=SimpleNamespace(root=root,_timed_mix=None,is_simulation_mode=lambda:False,_latest_camera_packet=None,
            camera_running=True,open_loop_live_status_var=tk.StringVar(root),_open_loop_journal=None,
            open_loop_output_root=Path(tmp)/'hardware_open_loop',_timed_mix_owned=False,
            auto_running=False,hardware_auto_owned=False,_experiment_active=False,_open_loop_plan=None,
            _draw_matrix_canvas=lambda:None,bench_letter_var=tk.StringVar(root,value=bench_pattern or 'CSE'),
            open_loop_kind_var=tk.StringVar(root,value=f'{bench_pattern} 实物字形'),open_loop_status_var=tk.StringVar(root))
        w=LiveObserver(a);w.open(bench_pattern or 'CSE',bool(bench_pattern));w.win.withdraw();w.tick()
        anchor=time.perf_counter_ns()
        rx=lambda i:int(rows[i]['host_receive_perf_counter_ns'])
        requested=False;result={};ages=[];ui_gaps=[];accepted=[];last_row=None
        packets=Queue(1);stop=Event()
        def feed():
            for i in range(start,len(rows)):
                if stop.is_set():break
                ok,image=cap.read()
                if not ok:break
                ns=anchor+rx(i)-rx(start)
                if stop.wait(max(0,(ns-time.perf_counter_ns())/1e9)):break
                packet=SimpleNamespace(image_bgr=image,video_id='offline',timing=SimpleNamespace(
                    receive_perf_counter_ns=ns,capture_epoch=int(rows[i]['capture_epoch']),
                    capture_frame_id=int(rows[i]['sdk_frame_number'])))
                try:packets.get_nowait()
                except Empty:pass
                packets.put_nowait((i,packet))
        producer=Thread(target=feed,daemon=True);producer.start()
        i=start;last_ui=time.perf_counter_ns()
        try:
            while producer.is_alive() or not packets.empty() or (a._latest_camera_packet and
                    time.perf_counter_ns()-a._latest_camera_packet.timing.receive_perf_counter_ns<250_000_000):
                try:i,a._latest_camera_packet=packets.get_nowait()
                except Empty:pass
                root.update()
                pulse=time.perf_counter_ns()
                ui_gaps.append((pulse-last_ui)/1e6);last_ui=pulse
                if w.pools.rows:
                    row=w.pools.rows[-1]
                    if row[1:4]!=last_row:
                        ages.append((pulse-row[3])/1e6);accepted.append(row[2]);last_row=row[1:4]
                time.sleep(.003)
                if not requested and str(w.plan_btn['state'])=='normal':
                    result['pool_states']=w.pools.stable()
                    w.plan_btn.invoke();requested=True
                if w.plan is not None and 'planned_drops' not in result:
                    if bench_pattern:
                        checked,_=w.checked_bench(bench_pattern)
                        assert checked is w.plan and checked.bind_initial(set()).routes==checked.routes
                    result.update(planned_drops=len(w.plan.routes),planned_steps=w.plan.length-1,
                                  pattern=bench_pattern or 'CSE',bench_precheck=bool(bench_pattern))
                    if not bench_pattern:result.update(cse_drops=len(w.plan.routes),cse_steps=w.plan.length-1)
                    planned=w.plan
                    w.slider.set(w.plan.length-1);w.select(w.plan.length-1)
                # Task receipts are independent of the lifecycle of the simulated CSE plan.
                if rx(i)>receipts[0] and a._timed_mix is None:
                    s=ZjuSequence(recipe,1);s.index=recipe.length
                    a.__dict__.update(_timed_mix=s,_open_loop_plan=recipe,_timed_mix_kind='open_loop',
                        _timed_mix_owned=True,_zju_applied_ns=anchor+receipts[0]-rx(start),is_connected=True,
                        hardware_state_uncertain=False,_timed_mix_disconnect_requested=False,
                        _timed_mix_release_requested=False,_timed_mix_worker=None,
                        _open_loop_state_rejection=lambda _:None)
                actual=w.pose_context
                if ('planned_drops' in result and a._timed_mix is not None and actual and actual[0] is a._timed_mix
                        and actual[-1]=='实物' and len(w.pose.stable())==len(recipe.routes)
                        and w.pose.valid(time.perf_counter_ns())
                        and f'实物第 {recipe.length-1} 拍' in a.open_loop_live_status_var.get()):
                    result['final_position_observations']=w.pose.stable()
                    result['panel']=a.open_loop_live_status_var.get()
                    result['terminal_sdk_frames']=[row[2] for row in w.pose.rows]
                    break
            if 'panel' not in result:
                raise RuntimeError(f'incomplete offline replay: {result}; {w.info.get()}; {w.stage_label.get()}')
            a.camera_running=False
            limit=time.monotonic()+.25
            while time.monotonic()<limit:root.update();time.sleep(.005)
            assert not w.pose.stable()
            result.update(hardware_io=False,timing='paced replay; not live device latency',loss_of_frames_revoked=True)
            result['replay_metrics']=dict(accepted_frames=len(accepted),sdk_span=accepted[-1]-accepted[0]+1,
                result_age_p95_ms=round(float(np.percentile(ages,95)),1),
                gui_heartbeat_gap_p95_ms=round(float(np.percentile(ui_gaps,95)),1),
                gui_heartbeat_gap_max_ms=round(max(ui_gaps),1))
            if output:
                folder=export_preview(planned,output,dict(kind='paced_replay_no_device',source_video=str(avi),
                    source_steps=str(steps.resolve()),pool_states=result['pool_states']),bench_pattern or 'CSE')
                (folder/'回放验收.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
                result['output']=str(folder.resolve())
            return result
        finally:
            stop.set();producer.join();w.shutdown();root.destroy();cap.release()


if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('avi',type=Path)
    ap.add_argument('--start',type=int,required=True);ap.add_argument('--steps',type=Path,required=True)
    ap.add_argument('--output',type=Path)
    ap.add_argument('--bench-pattern',choices=['CSE','ZJU'])
    args=ap.parse_args()
    print(json.dumps(run(args.avi,args.start,args.steps,args.output,args.bench_pattern),ensure_ascii=False,indent=2))
