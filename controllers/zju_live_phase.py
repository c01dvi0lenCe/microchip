"""Operator-assisted pose recovery for the visible, dark-blue ZJU bench sample."""
import json
import time
from pathlib import Path
from tkinter import messagebox
from uuid import uuid4

import cv2
import numpy as np

from dmf.layout import cell_from_electrode_id as cell
from dmf.vision.auto_move import locate_field
from dmf.vision.image_io import write_image
from dmf.vision.shadow_step import CoreGrid
from .zju_global import POOLS, HOLD_ONLY


def observed_sites(image):
    field=locate_field(image)
    if field is None:raise ValueError('未定位完整阵列')
    grid=CoreGrid(field.corners)
    pitch=24
    scale=np.float64([[pitch,0,3*pitch],[0,pitch,3*pitch],[0,0,1]])
    rect=cv2.warpPerspective(image,scale@grid.forward,(26*pitch,26*pitch))
    b,g,r=cv2.split(rect.astype(np.int16))
    copper=(r>52)&(r-g>14)&(r-b>22)
    dye=(b-r>12)&(r<52)&(g<70)
    def tiles(mask):
        return mask.reshape(26,pitch,26,pitch).transpose(0,2,1,3)
    centers=tiles(dye)[:,:,5:-5,5:-5].mean(axis=(2,3))
    cover=tiles(dye).mean(axis=(2,3))
    background=tiles(copper)[:,:,5:-5,5:-5].mean(axis=(2,3))
    def idx(i):
        y,x=cell(i);return y+3,x+3
    if not any(centers[idx(p)]>.5 for p in POOLS|HOLD_ONLY):
        raise ValueError('没有可辨识的深色样品参照；不能把漏检当作空阵列')
    sites=set();uncertain=[]
    for eid in (*range(1,401),*range(401,417,2),417,418,419,420):
        j=idx(eid)
        if centers[j]>=.7 and cover[j]>=.35:sites.add(eid)
        elif cover[j]>=.13 or centers[j]>=.10 or background[j]<.55:uncertain.append(eid)
    if uncertain:raise ValueError(f'跨格、遮挡或对比不足，请核对电极 {uncertain[:12]}')
    return sites


def match_phase(plan,observed):
    signatures=[set(plan.positions_at(k).values())-POOLS for k in range(plan.length)]
    hits=[k for k,sites in enumerate(signatures) if sites==observed]
    if len(hits)==1:return hits[0]
    if hits:raise ValueError(f'与多个拍号 {hits} 相符')
    nearest=min(range(plan.length),key=lambda k:len(signatures[k]^observed))
    raise ValueError(f'无完全匹配；最接近第 {nearest} 拍，缺 {sorted(signatures[nearest]-observed)}，'
                     f'多 {sorted(observed-signatures[nearest])}')


def start_recognition(app):
    seq=app._timed_mix;r=app._zju_refill;status=app.open_loop_status_var.set
    if getattr(app,'_zju_recognizing',None) is not None:return
    not_before=app._zju_applied_ns
    def guard():
        if (app._timed_mix is not seq or not app._timed_mix_owned or not seq.running or not seq.suspended
                or app._zju_refill is not r or seq.pending is not None
                or app._timed_mix_worker is not None or app._open_loop_manual_queue
                or app._open_loop_manual_inflight or app.hardware_state_uncertain
                or app._open_loop_journal.error or app._timed_mix_release_requested or app._timed_mix_disconnect_requested
                or app._active_electrode_ids()!=r.active or app._open_loop_state_rejection(r.active)):
            raise ValueError('任务或电极状态已改变')
        if not app.is_simulation_mode() and not app.is_connected:raise ValueError('串口未连接')
        if not app.camera_running or app.is_simulation_mode():raise ValueError('请开启实物相机预览')
    def fresh():
        guard()
        p=app._latest_camera_packet
        ns=getattr(getattr(p,'timing',None),'receive_perf_counter_ns',None)
        if (ns is None or p.timing.capture_frame_id is None or not 0<=time.perf_counter_ns()-ns<=250_000_000
                or ns<=not_before):return None
        return p,ns
    token=object();app._zju_recognizing=token
    window=[];deadline=time.monotonic()+5;approved=None
    def finish(msg):
        if app._zju_recognizing is token:app._zju_recognizing=None
        if app._timed_mix is seq and seq.running:status(msg)
    def poll():
        nonlocal approved,deadline,not_before
        if app._zju_recognizing is not token:return
        try:
            if time.monotonic()>deadline:raise ValueError('未取得连续清晰的五帧')
            custom=getattr(app,'_open_loop_running_kind',None)=='自由布局 实物规划'
            if custom:
                guard()
                try:evidence=app.layout_desk.resume_sites(not_before)
                except ValueError as exc:
                    status(f'等待新鲜且无歧义的画面：{exc}');app.root.after(60,poll);return
                packet=None if evidence is None else (evidence[0],evidence[0].timing.receive_perf_counter_ns)
            else:packet=fresh()
            if packet is None:
                app.root.after(20,poll);return
            p,ns=packet;epoch,frame=p.capture_key
            if window and window[-1][:2]==(epoch,frame):
                app.root.after(20,poll);return
            if custom:
                sites=evidence[1]
                hits=[k for k in range(seq.plan.length) if sites=={i for i in seq.plan.positions_at(k).values() if i<=400}]
                if len(hits)!=1:raise ValueError('核心液滴分布不唯一匹配拍号')
                phase=hits[0]
                if any(i>400 for i in seq.plan.positions_at(phase).values()):
                    raise ValueError('池口尚未分离的液滴不能自动认拍，请人工核对')
            else:
                sites=observed_sites(p.image_bgr);phase=match_phase(seq.plan,sites)
            if time.perf_counter_ns()-ns>250_000_000:raise ValueError('本帧结果已过期')
            if approved is not None and (epoch,phase)!=approved:raise ValueError('确认期间画面已变，请重新认拍')
            if window and (epoch!=window[-1][0] or frame!=window[-1][1]+1 or phase!=window[-1][3]
                           or not 0<ns-window[-1][2]<=250_000_000):window.clear()
            window.append((epoch,frame,ns,phase))
            if len(window)<5 or ns-window[0][2]<250_000_000:
                status(f'画面候选第 {phase} 拍，正在连续核对');app.root.after(20,poll);return
            active=seq.plan.active_at(phase)
            if len(active)>app._zju_limits[1]:raise ValueError('本拍超过同时导通上限')
            if approved is None:
                if not messagebox.askyesno('按相机画面恢复此拍',
                    f'原第 {r.phase} 拍，画面唯一匹配第 {phase} 拍。\n观察位置：{sorted(sites)}\n'
                    f'恢复此拍需开 {sorted(active-r.active)}，关 {sorted(r.active-active)}。\n'
                    '请核对装夹方向、液滴及出口。确认只恢复本拍？下一拍仍须点“单步”。',
                    default='no',parent=app.root):
                    finish('已取消恢复，保持暂停');return
                approved=(epoch,phase);deadline=time.monotonic()+5
                window.clear()
                not_before=time.perf_counter_ns()
                app.root.after(140,poll);return
            current,stamp=p,ns
            folder=Path(app._open_loop_output_dir)/('phase_match_'+uuid4().hex[:10])
            folder.mkdir()
            if not write_image(folder/'source.jpg',current.image_bgr):raise OSError('无法保存认拍原帧')
            (folder/'match.json').write_text(json.dumps(dict(from_phase=r.phase,matched_phase=phase,
                sites=sorted(sites),frames=window,confirmed_frame=current.capture_key,
                confirmed_receive_ns=stamp),ensure_ascii=False,default=str),encoding='utf8')
            # File I/O and the operator dialog must not authorize stale output.
            guard()
            if time.perf_counter_ns()-stamp>250_000_000:raise ValueError('记录期间帧已过期，请重新认拍')
            app._zju_recognizing=None
            app._zju_restore_matched(phase)
        except (ValueError,OSError,RuntimeError,cv2.error) as exc:
            app.log(f'相机认拍未恢复：{exc}')
            manual='人工确认本拍' if getattr(app,'_open_loop_running_kind',None)=='自由布局 实物规划' else '人工确认并走一拍'
            finish(f'保持暂停：{exc}。可手动处理后重试，或点“{manual}”')
    status('正在按相机实时画面认拍');poll()
