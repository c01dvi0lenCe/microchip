"""Machine-local operator preferences. No device is opened from this dialog."""
from pathlib import Path
import tkinter as tk
from tkinter import ttk,filedialog,messagebox
import yaml

from dmf.experiment.camera_config import load_camera_config


def merge_local(path, updates):
    data=yaml.safe_load(path.read_text(encoding='utf-8')) if path.exists() else {}
    if data is None:data={}
    if not isinstance(data,dict):raise ValueError('本地设置不是有效的配置表')
    def merge(target,source):
        for k,v in source.items():
            if isinstance(v,dict):merge(target.setdefault(k,{}),v)
            else:target[k]=v
    merge(data,updates)
    temp=path.with_suffix('.yaml.tmp')
    temp.write_text(yaml.safe_dump(data,allow_unicode=True),encoding='utf-8')
    temp.replace(path)


def show_settings(app):
    parent=app.root
    cfg=Path(__file__).resolve().parents[1]/'configs'
    try:params=load_camera_config()['source']['parameters']
    except Exception as exc:messagebox.showerror('相机设置',str(exc),parent=parent);return
    win=tk.Toplevel(parent);win.title('相机与检测设置');win.transient(parent);win.grab_set()
    values={}
    for i,(key,label,value) in enumerate((
            ('model','G4 模型文件夹',app.vision_package_var.get()),('device','推理设备',app._vision_settings['device']),
            ('serial','相机序列号',params.get('serial_number','')),('sdk','SDK 文件夹',params.get('sdk_python_path','')))):
        ttk.Label(win,text=label).grid(row=i,column=0,sticky='w',padx=8,pady=4)
        var=values[key]=tk.StringVar(win,value=value)
        widget=(ttk.Combobox(win,textvariable=var,values=('auto','cuda','cpu'),state='readonly')
                if key=='device' else ttk.Entry(win,textvariable=var,width=48))
        widget.grid(row=i,column=1,sticky='ew',padx=3)
        if key in ('model','sdk'):
            def choose(v=var):
                p=filedialog.askdirectory(parent=win)
                if p:v.set(p)
            ttk.Button(win,text='选择',command=choose).grid(row=i,column=2,padx=4)
    def save():
        if app.camera_recording or app._recording_vision:return
        try:
            device=values['device'].get()
            model=values['model'].get().strip()
            if not model:raise ValueError('请填写模型目录，或取消以保留当前设置')
            merge_local(cfg/'realtime_vision.local.yaml',dict(model_package=model,device=device))
            merge_local(cfg/'camera_mvs.local.yaml',dict(source=dict(parameters=dict(
                serial_number=values['serial'].get().strip(),sdk_python_path=values['sdk'].get().strip()))))
            app.vision_package_var.set(model);app._vision_settings['device']=device
        except Exception as exc:messagebox.showerror('设置未保存',str(exc),parent=win);return
        win.destroy();app.vision_status_var.set('设置已保存；相机设置在下次开启预览时生效')
    ttk.Button(win,text='保存设置',command=save).grid(row=4,column=1,sticky='e',pady=6)
    if getattr(app,'_operator_only',False):
        desk=getattr(app,'layout_desk',None)
        if desk:
            def capture():
                win.destroy();desk.capture_reference()
            ttk.Button(win,text='重新记录未加样背景',command=capture).grid(row=4,column=0,padx=8,pady=6)
        return
    def switch_watches():
        if app._vision_detector is not None or app.camera_recording or app._recording_vision:return
        group=app.vision_mode_var.get()!='多滴同帧'
        app.vision_mode_var.set('多滴同帧' if group else '单任务')
        app._vision_pixel_regions.clear();app._watch_domain=None;app._vision_selecting=False
        app._outlet_seeds={};app._outlet_tracks={};app._outlet_pick=None
        app._mix_pair=();app._mix_window=None;app._mix_target=None
        app._vision_binding=None;app._vision_follow_open_loop=False;app._vision_context_signature=None
        app.vision_region_var.set('自动');win.destroy()
        app.vision_status_var.set('多滴同帧观察：为每滴各框一个互不重叠的小区域，仅记录，不驱动电极'
                                  if group else '单任务：请重新选择一个检测区')
    ttk.Button(win,text='切回单滴观察' if app.vision_mode_var.get()=='多滴同帧' else '多滴同帧观察（只读）',
               command=switch_watches).grid(row=5,column=0,columnspan=2,sticky='w',padx=8,pady=4)
    if app.vision_mode_var.get()=='多滴同帧' and app._latest_camera_packet is not None:
        ttk.Button(win,text='载入观察区',command=lambda:(win.destroy(),app._load_vision_setup())).grid(row=5,column=2)
    if app._latest_camera_packet is not None:
        def locate():
            win.destroy();app._locate_vision_chip()
        ttk.Button(win,text='核对整芯片范围',command=locate).grid(row=4,column=0,padx=8,pady=6)
        ttk.Button(win,text='清除芯片框',command=lambda:(win.destroy(),app._reset_vision_roi())).grid(row=4,column=2,padx=4)
