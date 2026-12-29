"""One-recording optical review; the only electrical interface here is a read-only event stream."""
import csv
import json
from pathlib import Path
import time
import tkinter as tk
from tkinter import messagebox,simpledialog,ttk

import cv2
import numpy as np
from PIL import Image,ImageTk

from dmf.experiment.config import load_config
from dmf.vision.shadow_step import CoreGrid,ShadowStep


def setup_trial(app):
    app._contact_setup=None
    app._shadow_setup=None
    d=app._vision_detector
    if app.camera_recording or app._recording_vision or not getattr(d,'footprint',None):
        app.vision_status_var.set('请开启预览和只读检测，芯片定位后、录像前设置单步验收')
        messagebox.showinfo('单步验收','装片后点“开启预览”，再点“开启只读检测”，等芯片定位后设置。无芯片仍可正常录像。',parent=app.root)
        return
    field=d.footprint;p=app._latest_camera_packet
    if not p:return
    src=simpledialog.askinteger('只读单步验收','源电极 ID（1 至 400）',minvalue=1,maxvalue=400,parent=app.root)
    if src is None:return
    dst=simpledialog.askinteger('只读单步验收','相邻目标电极 ID',minvalue=1,maxvalue=400,parent=app.root)
    if dst is None:return
    count=simpledialog.askinteger('只读单步验收','本次核心阵列内的独立液滴数（5 或 6）',minvalue=5,maxvalue=6,parent=app.root)
    if count is None:return
    if sum(abs(a-b) for a,b in zip(divmod(src-1,20),divmod(dst-1,20)))!=1:
        messagebox.showerror('单步验收','两个电极不相邻',parent=app.root);return
    grid=CoreGrid(field.corners);x,y,w,h=field.roi
    scale=580/max(w,h);im=cv2.resize(p.image_bgr[y:y+h,x:x+w],None,fx=scale,fy=scale)
    for eid in range(1,401):
        pts=np.int32(np.rint((grid.polygon(eid)-[x,y])*scale))
        color=(0,240,250) if eid==src else (60,230,90) if eid==dst else (150,145,135)
        cv2.polylines(im,[pts],True,color,3 if eid in (src,dst) else 1)
        if eid in (src,dst,1,20,381,400):
            pos=tuple(np.int32(pts.mean(axis=0)))
            cv2.putText(im,str(eid),pos,0,.44,(10,10,10),3,cv2.LINE_AA)
            cv2.putText(im,str(eid),pos,0,.44,color,1,cv2.LINE_AA)
    win=tk.Toplevel(app.root);win.title('本次装夹：核对电极投影');win.transient(app.root);win.grab_set()
    photo=ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(im,cv2.COLOR_BGR2RGB)),master=win)
    label=ttk.Label(win,image=photo);label.image=photo;label.pack()
    ttk.Label(win,text=f'黄色源格 {src}，绿色目标格 {dst}。请核对角点编号及液滴附近的格线。').pack()
    def confirm():
        if app._vision_detector is d and d.footprint is field and not app._recording_vision and not app.camera_recording:
            app._shadow_setup=(d,field,src,dst,count)
            app.log(f'已核对本次装夹：{src} → {dst}，{count} 滴；仅下一段录像记录拟推进')
        else:app.log('芯片位置或录像状态已变化，请重新核对')
        win.destroy()
    ttk.Button(win,text='投影一致，用于下一段只读验收',command=confirm).pack(side='left')
    ttk.Button(win,text='取消',command=win.destroy).pack(side='right')


def start_trial(app,session):
    setup=getattr(app,'_shadow_setup',None);app._shadow_setup=None
    if not setup:return
    d,field,src,dst,n=setup
    if session['detector'] is not d or d.footprint is not field:
        raise ValueError('芯片位置已变化，请重新核对')
    actual=getattr(getattr(app,'_hardware_camera_source',None),'device_snapshot',{})
    if ((actual.get('Width'),actual.get('Height'))!=(5472,3648) or actual.get('requested_fps')!=8
            or not actual.get('AcquisitionFrameRateEnable') or not 7.6 <= (actual.get('ResultingFrameRate') or 0) <= 8.4):
        raise ValueError('未核实全分辨率 8 fps 相机回读，仅保留录像和跟踪')
    cfg=load_config(Path(__file__).resolve().parents[1]/'configs/chapter2_experiment.yaml')['state']
    trial=ShadowStep(field.corners,src,dst,n,cfg)
    app.electrode_event_stream.subscribe(trial.receipts.emit)
    session.update(shadow=trial,shadow_field=field)
    session['data']['shadow_step']=dict(source=src,target=dst,count=n,scope='operator_checked_optical_core',
        corners=field.corners,eta_arr=cfg['eta_arr'],status=trial.status,proposal=None,control_output=False)


def observe_trial(app,d,group,states,fresh):
    s=app._recording_vision
    if not s or 'shadow' not in s or s['data']['status']!='recording':return ''
    trial=s['shadow'];p=group[0].packet
    if not p.timing.recording_path or Path(p.timing.recording_path)!=s['video']:return ''
    old=trial.proposal
    if d.footprint is not s['shadow_field']:trial.invalidate('芯片位置变化，需重新核对')
    if not trial.invalid:
        try:trial.observe(group,states,fresh,time.perf_counter_ns)
        except (ValueError,IndexError,KeyError,cv2.error,TypeError) as exc:
            trial.invalidate('观测数据无效，本段不判定')
            s['data']['errors'].append('shadow_observation_invalid: '+str(exc))
    if old is None and trial.proposal:
        d._event('would_advance',capture=p.capture_identity,detail=json.dumps(trial.proposal),packet=p)
        app.log('视觉拟推进已记录（只读）：'+trial.mover)
    return trial.status


def finish_trial(app,s):
    if 'shadow' not in s:return
    trial=s.pop('shadow')
    app.electrode_event_stream.unsubscribe(trial.receipts.emit)
    s['data']['shadow_step'].update(status=trial.status,proposal=trial.proposal,anchors=trial.anchors)


def avi_evidence(timestamps,proposal):
    """Match the live decision window to consecutive written frames on stop."""
    first,last=proposal['first_sdk'],proposal['last_sdk']
    found=[]
    with timestamps.open(encoding='utf-8-sig',newline='') as handle:
        for row in csv.DictReader(handle):
            if row['capture_epoch']!=str(proposal['capture_epoch']):continue
            sdk=int(row['sdk_frame_number'])
            if first<=sdk<=last:
                found.append((sdk,int(row['video_frame_index']),int(row['host_receive_perf_counter_ns'])))
    if (len(found)!=last-first+1 or not found or
            any(s!=first+i or v!=found[0][1]+i for i,(s,v,_) in enumerate(found)) or
            (found[0][2],found[-1][2])!=(proposal['first_receive_ns'],proposal['last_receive_ns'])):
        return None
    return dict(first_frame_index=found[0][1],last_frame_index=found[-1][1],index_base=0)
