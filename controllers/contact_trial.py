"""GUI preparation and file indexing for one read-only parallel A-B-C step."""
import csv
import json
from pathlib import Path
from threading import Thread
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import cv2
from PIL import Image, ImageTk
from dmf.layout import electrode_id

from dmf.vision.contact_geometry import validate_routes
from dmf.vision.contact_trial import ContactTrial


def setup_contact(app):
    app._contact_setup=None
    detector=app._vision_detector;field=getattr(detector,'footprint',None)
    packet=app._latest_camera_packet
    if field is None or packet is None or app._recording_vision or app.camera_recording:
        messagebox.showinfo('C 接触记录','请先开启实物预览，再点“开启只读检测”，在录像前核对本步路线。',parent=app.root);return
    suggestions=[]
    for item in getattr(app,'multi_assignments',()):
        start=getattr(app,'multi_step_index',0)
        path=item.scheduled_path[start:start+3]
        if len(path)<2 or path[0]==path[1]:continue
        if len(path)!=3 or None in path or len(set(path))!=3 or any(
                not (0<=r<20 and 0<=c<20) for r,c in path):
            suggestions=[];break  # Never silently prefill only a subset of a moving group.
        suggestions.append('-'.join(str(electrode_id(*cell)) for cell in path))
    value=simpledialog.askstring('C 接触记录（只读）','本步各滴 A-B-C 路线，用分号分隔',
                initialvalue='; '.join(suggestions),parent=app.root)
    if not value:return
    try:
        routes=[tuple(int(k) for k in row.strip().split('-')) for row in value.replace('；',';').split(';')]
        validate_routes(routes)
    except (TypeError,ValueError) as exc:
        messagebox.showerror('路线无效',str(exc),parent=app.root);return
    count=simpledialog.askinteger('C 接触记录','场内独立液滴总数（含保持滴）',
              initialvalue=max(len(routes),detector.scene_count),minvalue=len(routes),maxvalue=32,parent=app.root)
    if count is None:return
    packet=app._latest_camera_packet
    def current():
        return (app._vision_detector is detector and detector.footprint is field
                and not app._recording_vision and not app.camera_recording)
    result=[]
    def prepare():
        try:
            trial=ContactTrial(field,routes,count,packet.image_bgr)
            trial.reference_capture=dict(epoch=packet.capture_key[0],sdk=packet.capture_key[1],
                                         receive_ns=packet.timing.receive_perf_counter_ns)
            x,y,w,h=field.roi;s=570/max(w,h)
            im=cv2.resize(packet.image_bgr[y:y+h,x:x+w],None,fx=s,fy=s)
            for route in routes:
                for eid,color in zip(route,[(40,210,255),(60,240,100),(240,180,30)]):
                    pts=((trial.grid.polygon(eid)-[x,y])*s).round().astype('int32')
                    cv2.polylines(im,[pts],True,color,2)
                    cv2.putText(im,str(eid),tuple(pts.mean(axis=0).astype('int32')),0,.42,color,1,cv2.LINE_AA)
                geom=trial.geometry[route[0]]
                outlines,_=cv2.findContours(geom.masks[2],cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
                cv2.polylines(im,[((c+geom.origin-[x,y])*s).round().astype('int32') for c in outlines],
                              True,(240,180,30),1)
            result.append((trial,Image.fromarray(cv2.cvtColor(im,cv2.COLOR_BGR2RGB))))
        except Exception as exc:result.append(str(exc))
    thread=Thread(target=prepare,daemon=True);thread.start()
    def poll():
        if not current():return
        if thread.is_alive():app.root.after(60,poll);return
        if isinstance(result[0],str):
            messagebox.showerror('齿边参考未建立',result[0],parent=app.root);return
        trial,img=result[0]
        win=tk.Toplevel(app.root);win.title('核对本步：黄色 A，绿色 B，蓝色 C');win.transient(app.root);win.grab_set()
        photo=ImageTk.PhotoImage(img,master=win);lbl=ttk.Label(win,image=photo);lbl.image=photo;lbl.pack()
        def confirm():
            if current():
                app._shadow_setup=None;app._contact_setup=(detector,trial)
                app.log(f'已核对 {len(routes)} 条 C 路线，下段录像只记录，不切电极')
            win.destroy()
        ttk.Button(win,text='B、C 空闲且位置一致，仅记录下段',command=confirm).pack(side='left')
        ttk.Button(win,text='取消',command=win.destroy).pack(side='right')
    poll()


def start(app,session):
    setup=getattr(app,'_contact_setup',None);app._contact_setup=None
    if not setup:return
    d,trial=setup
    if session['detector'] is not d or d.footprint is not trial.field:
        session['data']['errors'].append('C 记录未启动：定位已改变');return
    trial.video=session['video']
    app.electrode_event_stream.subscribe(trial.receipts.emit)
    session['contact']=trial;d.contact_trial=trial
    session['data']['contact_trial']=dict(status='recording',routes=trial.routes,control_output=False)


def finish(app,session):
    trial=session.pop('contact',None)
    if trial is None:return
    session['detector'].contact_trial=None
    app.electrode_event_stream.unsubscribe(trial.receipts.emit)
    session['data']['contact_trial']=trial.close()


def attach_avi(trial,timestamps):
    needed={(e['capture_epoch'],s) for e in trial['events'] for s in
            range(e.get('first_sdk',e['sdk']),e['sdk']+1)}
    if not needed:return
    frames={};start=None
    with Path(timestamps).open(encoding='utf-8-sig',newline='') as fp:
        for r in csv.DictReader(fp):
            ns=int(r['host_receive_perf_counter_ns'])
            if start is None:start=ns
            key=int(r['capture_epoch']),int(r['sdk_frame_number'])
            if key in needed:
                frames[key]=None if key in frames else (int(r['video_frame_index']),ns)
    for e in trial['events']:
        ep=e['capture_epoch'];end=frames.get((ep,e['sdk']))
        matched=end is not None and end[1]==e['capture_ns']
        e['avi_frame']=end[0] if matched else None
        e['capture_from_video_start_s']=round((e['capture_ns']-start)/1e9,6) if matched else None
        e['decision_from_video_start_s']=round((e['decision_ns']-start)/1e9,6) if matched else None
        e['avi_window_complete']=bool(matched and all(
            frames.get((ep,i)) and frames[ep,i][0]==end[0]+i-e['sdk']
            for i in range(e.get('first_sdk',e['sdk']),e['sdk']+1)))


def write_events(path,events):
    fields=['event','id','route','ids','avi_frame','capture_from_video_start_s','decision_from_video_start_s',
            'age_ms','sdk','first_sdk','ack_sequence','capture_ns','decision_ns','nominal_px','inner_px',
            'avi_window_complete','boundary_sensitive_ids','control_output']
    with Path(path).open('x',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader()
        for e in events:
            writer.writerow({k:json.dumps(e[k],ensure_ascii=False) if isinstance(e[k],(list,dict)) else e[k]
                             for k in fields if k in e})
