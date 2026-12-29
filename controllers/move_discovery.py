"""One still image to nominate moving droplets, never a live/control observation."""
from pathlib import Path
import tkinter as tk
import uuid

import cv2
from PIL import Image, ImageTk

from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.whole_chip import WholeChipDetector


def find_once(app):
    packet=app._latest_camera_packet
    roi=app._vision_roi
    if not roi:
        app.vision_status_var.set('请先在设置中定位芯片，或直接点选两滴');return
    if packet is None or app._vision_detector or app.camera_recording or getattr(app,'_finder',None):return
    domain=app._packet_domain(packet)
    package=Path(app.vision_package_var.get());device=app._vision_settings['device']
    def current():
        p=app._latest_camera_packet
        return (app.camera_running and not app.camera_recording and not app._vision_detector
                and p is not None and app._packet_domain(p)==domain and app._vision_roi==roi
                and p.capture_key[0]==packet.capture_key[0])
    try:
        detector=WholeChipDetector(lambda:NativeTileG4Predictor(package,device=device),
                                   app._vision_output_root/('locate_'+uuid.uuid4().hex[:10]),roi)
    except Exception as exc:
        app.vision_status_var.set('未能开始查找：'+str(exc));return
    app._finder=detector
    detector.submit(packet)
    app.vision_status_var.set('正在从一张芯片原帧找候选；请保持液滴不动')
    def poll():
        result=detector.poll_result()
        if result is None and current() and not detector.stopping.is_set():
            app.root.after(80,poll);return
        detector.stop()
        def retired():
            if detector.worker.is_alive():
                app.root.after(60,retired);return
            if app._finder is detector:app._finder=None
            if not current():return
            if not result or result.mask is None:
                app.vision_status_var.set('未取得候选，可直接点选两滴：'+
                    (detector.error or getattr(result,'error','')));return
            _choose(app,result,current)
        retired()
    app.root.after(80,poll)


def _choose(app,result,current):
    x,y,w,h=result.roi
    scale=min(820/w,570/h,1.)
    size=(max(1,round(w*scale)),max(1,round(h*scale)))
    image=cv2.resize(result.packet.image_bgr[y:y+h,x:x+w],size,interpolation=cv2.INTER_AREA)
    mask=cv2.resize(result.mask[y:y+h,x:x+w],size,interpolation=cv2.INTER_NEAREST)
    contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(image,contours,-1,(60,190,60),1)
    win=tk.Toplevel(app.root);win.title('芯片定位快照（不是实时画面）')
    label=tk.Label(win,text='依次点任务液滴 A、B 内部；若液滴已移动，请关闭后重取快照')
    label.pack()
    canvas=tk.Canvas(win,width=size[0],height=size[1],highlightthickness=0)
    canvas.pack();photo=ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(image,cv2.COLOR_BGR2RGB)),master=canvas)
    canvas.create_image(0,0,anchor='nw',image=photo);canvas.image=photo
    selected=[]
    def pick(e):
        if not current():win.destroy();return
        u=x+int(e.x*w/size[0]);v=y+int(e.y*h/size[1])
        if not (x<=u<x+w and y<=v<y+h and result.mask[v,u]):
            label.config(text='请点绿色轮廓内部；漏检时关闭此窗，在预览上直接点选');return
        parts=[p for p in result.components if _inside(p['bbox_xywh'],u,v)]
        if len(parts)!=1 or parts[0]['component_id'] in [i for i,_ in selected]:
            label.config(text='候选不唯一，或两次选中了同一滴');return
        selected.append((parts[0]['component_id'],(u,v)))
        if len(selected)==1:
            canvas.create_text(e.x,e.y,text='A',fill='white');label.config(text='再点任务液滴 B');return
        win.destroy();app._start_pair_pick(move_only=True)
        app._pair_clicks=[pt for _,pt in selected]
        app.vision_status_var.set('已选候选 A、B。请在实时预览点两个相邻核心电极的中心以估计格距')
    canvas.bind('<Button-1>',pick)


def _inside(box,x,y):
    a,b,w,h=box
    return a<=x<a+w and b<=y<b+h
