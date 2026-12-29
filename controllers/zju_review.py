"""One immutable post-ACK source frame, offline inspection, no actuation."""
import json
from pathlib import Path
from queue import Queue, Empty
from threading import Thread
import time
from uuid import uuid4

from dmf.layout import cell_from_electrode_id
from .zju_global import GlobalPlan


def review(image, ids, predictor, output, provenance):
    import cv2
    import numpy as np
    from dmf.vision.auto_move import locate_field
    from dmf.vision.shadow_step import CoreGrid
    from dmf.vision.image_io import write_image
    field=locate_field(image)
    if field is None:raise ValueError('本帧未定位核心阵列')
    grid=CoreGrid(field.corners)
    # The extension by one cell is an approximate throat region, not a Gerber fit.
    samples=[];views=[]
    for eid in sorted(set(ids)):
        r,c=cell_from_electrode_id(eid)
        pts=np.float32([[(c,r),(c+1,r),(c+1,r+1),(c,r+1)]])
        poly=cv2.perspectiveTransform(pts,grid.inverse)[0]
        mid=poly.mean(axis=0)
        x,y=np.rint(mid).astype(int)-256
        tile=image[max(y,0):max(0,y+512),max(x,0):max(0,x+512)]
        if x<0 or y<0 or tile.shape!=(512,512,3):
            raise ValueError(f'目标 {eid} 周边超出原图')
        mask=predictor.predict_batch([tile])[0]
        if mask.shape!=(512,512):raise ValueError('模型掩膜尺寸不符')
        local=np.rint(poly-[x,y]).astype(np.int32)
        region=cv2.fillConvexPoly(np.zeros(mask.shape,np.uint8),local,1).astype(bool)
        pct=float(np.mean(mask[region]!=0)*100)
        raw=tile.copy();overlay=raw.copy()
        cs,_=cv2.findContours(np.uint8(mask!=0),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(overlay,cs,-1,(245,225,30),2)
        cv2.polylines(overlay,[local],True,(30,210,240),2)
        pair=cv2.resize(np.hstack([raw,overlay]),(480,240),interpolation=cv2.INTER_AREA)
        cv2.putText(pair,f'{eid}: {pct:.1f}%',(6,22),0,.6,(255,255,255),2,cv2.LINE_AA)
        views.append(pair)
        samples.append(dict(electrode=eid,roi_xywh=[int(x),int(y),512,512],
            approx_region_mask_percent=pct,kind='core' if eid<=400 else 'outlet'))
    if not views:raise ValueError('本拍无移动目标')
    if len(views)%2:views.append(np.full_like(views[0],245))
    mosaic=np.vstack([np.hstack(views[i:i+2]) for i in range(0,len(views),2)])
    output.mkdir(parents=True,exist_ok=False)
    write_image(output/'source.png',image)
    write_image(output/'review.jpg',mosaic)
    (output/'review.json').write_text(json.dumps(dict(**provenance,targets=samples,
        geometry='approximate_optical_grid',arrival_verified=False,control_output=False),
        ensure_ascii=False,indent=2),encoding='utf8')
    return samples


def start_snapshot(app):
    import os
    plan=app._open_loop_plan;seq=app._timed_mix
    status=app.open_loop_status_var.set
    if (not isinstance(plan,GlobalPlan) or getattr(seq,'plan',None) is not plan
            or not seq.index or seq.pending is not None or seq.transfer_ack_at is not None or app.is_simulation_mode()
            or not (app._timed_mix_owned or seq.complete) or app.hardware_state_uncertain):
        status('需实物全局拍已确认且无在途事务，才能核对原帧');return
    phase=seq.index-1;targets=plan.moved_at(phase)
    if not targets:status('本拍没有阵列移动目标；第 0 拍请人工核对六个出口是否已加样');return
    if getattr(app,'_zju_review_busy',False):status('上一张快照仍在分析');return
    p=app._latest_camera_packet
    ns=getattr(getattr(p,'timing',None),'receive_perf_counter_ns',None)
    age=time.perf_counter_ns()-ns if ns is not None else -1
    if (not app.camera_running or not 0<=age<=250_000_000 or ns<=app._zju_applied_ns
            or p.capture_identity is None or app._open_loop_state_rejection(plan.active_at(phase))):
        status('没有本拍回执后的新鲜相机原帧或电极状态已改变，请重新核对');return
    output=Path(app._open_loop_output_dir)/f'review_{phase:02d}_{uuid4().hex[:8]}'
    package=Path(app.vision_package_var.get())
    data=dict(phase=phase,source_receive_ns=ns,applied_seen_ns=app._zju_applied_ns,
              capture_epoch=p.capture_key[0],sdk_frame_number=p.capture_identity,
              planned_targets=targets,model_package=str(package))
    image=p.image_bgr.copy()
    done=Queue();app._zju_review_busy=True
    def work():
        try:
            from dmf.vision.native_inference import NativeTileG4Predictor
            predictor=NativeTileG4Predictor(package,device='cpu')
            review(image,targets.values(),predictor,output,data)
            done.put(None)
        except Exception as exc:done.put(str(exc))
    def poll():
        try:error=done.get_nowait()
        except Empty:app.root.after(100,poll);return
        app._zju_review_busy=False
        msg=f'第 {phase} 拍快照核对失败：{error}' if error is not None else f'第 {phase} 拍原帧与掩膜：{output}'
        app.log(msg)
        current=(app._timed_mix is seq and seq.index-1==phase and seq.pending is None
                 and app._zju_applied_ns==data['applied_seen_ns'] and (seq.running or seq.complete)
                 and app._timed_mix_worker is None and not app.hardware_state_uncertain
                 and not app._open_loop_state_rejection(plan.active_at(phase)))
        if current:status(msg)
        if error is None and current:
            try:os.startfile(str(output/'review.jpg'))
            except OSError:pass
    status(f'第 {phase} 拍快照分析中；不触发电极切换')
    Thread(target=work,daemon=True,name='zju-read-only-snapshot').start()
    app.root.after(100,poll)
