"""Tk owner of the optional read-only step, independent of recording."""
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from uuid import uuid4

from dmf.vision.e1_session import ObservationStep, load_profile
from dmf.vision.contact_geometry import ContactGeometry, validate_routes
from dmf.vision.shadow_step import CoreGrid


def link_recording(app,recording):
    active=getattr(app,"_e1_active",None)
    if active and recording:
        paths=recording["data"].setdefault("e1_readonly_sessions",[])
        path=str(active[1].log.path)
        if path not in paths:paths.append(path)


def stop(app):
    active=getattr(app,"_e1_active",None)
    if active:
        app._e1_active=None
        detector,session=active
        detector.e1=None
        app.electrode_event_stream.unsubscribe(session.receive_electrode_event)
        session.close()
        app.log("只读任务结束："+str(session.log.path)+("；日志异常："+session.log.error if session.log.error else ""))


def show(app):
    w=getattr(app,"_e1_window",None)
    if w and w.winfo_exists():
        w.lift();return
    w=tk.Toplevel(app.root);app._e1_window=w;w.title("E1 单滴接触验收")
    status=tk.StringVar(value="未开始");profile=tk.StringVar()
    routes=tk.StringVar()
    timeout=tk.StringVar(value="30")
    policy=tk.StringVar(value="B");details=tk.StringVar(value="尚无有效单滴观测")
    ttk.Label(w,text="只读：B/C 开发判据对照，未启用自动电极切换").pack(anchor="w",padx=8,pady=4)
    form=ttk.Frame(w);form.pack(fill="x",padx=8)
    for i,(name,var,width) in enumerate((("指定路线 A-B-C",routes,28),("截止秒",timeout,5))):
        ttk.Label(form,text=name).grid(row=0,column=i,sticky="w")
        ttk.Entry(form,textvariable=var,width=width).grid(row=1,column=i,sticky="we")
    def pick():
        name=filedialog.askopenfilename(parent=w,filetypes=[("E1 装夹配置","*.json")])
        if name:profile.set(name)
    ttk.Button(form,text="选择装夹配置",command=pick).grid(row=1,column=3)
    ttk.Label(form,text="拟切换策略").grid(row=0,column=2)
    selector=ttk.Combobox(form,textvariable=policy,values=("B","C"),state="readonly",width=4)
    selector.grid(row=1,column=2)
    ttk.Label(w,textvariable=profile,wraplength=680).pack(anchor="w",padx=8)
    cols=("id","abc","identity","contact","streak","age","occ","why")
    table=ttk.Treeview(w,columns=cols,show="headings",height=8)
    for col,label,width in zip(cols,("ID","A/B/C","身份","接触","连续帧","年龄 ms","实际占据","资格/释放"),
                               (45,110,90,100,65,75,115,190)):
        table.heading(col,text=label);table.column(col,width=width)
    table.pack(padx=8,pady=4,fill="both",expand=True)
    ttk.Label(w,textvariable=status,wraplength=740).pack(anchor="w",padx=8)
    ttk.Label(w,textvariable=details,justify="left",wraplength=740).pack(anchor="w",padx=8)
    state={"loading":False,"closed":False}
    def start():
        if getattr(app,"_e1_active",None) or state["loading"]:return
        d=app._vision_detector;p=app._latest_camera_packet;field=getattr(d,"footprint",None)
        if not getattr(d,"auto_move",False) or field is None or p is None:
            status.set("请先开启预览，再点“开启只读检测”，等待整片定位。");return
        try:
            paths=[tuple(map(int,routes.get().strip().split("-")))]
            validate_routes(paths)
            n=1;bound=float(timeout.get());bundle=profile.get()
        except (ValueError,tk.TclError) as exc:
            status.set("请检查指定路线和时限："+str(exc));return
        source=getattr(app,"_hardware_camera_source",None)
        dev=dict(getattr(source,"device_snapshot",{}))
        directory=app._vision_output_root/("e1_"+uuid4().hex)
        state["loading"]=True;prepared=[]
        def prepare():
            try:
                model=getattr(getattr(d,"predictor",None),"manifest",{}) or {}
                geo,minimum,rule=load_profile(bundle,p,field,dev,model.get("weights_sha256")) if bundle else (None,None,"unregistered")
                estimates={}
                for path in paths:
                    try:estimates[path]=ContactGeometry(CoreGrid(field.corners),field.pitch,path,p.image_bgr,paths)
                    except ValueError:pass
                prepared.append((geo,minimum,rule,estimates))
            except Exception as exc:prepared.append(str(exc))
        worker=threading.Thread(target=prepare,daemon=True);worker.start()
        def armed():
            if state["closed"]:return
            if worker.is_alive():w.after(50,armed);return
            state["loading"]=False
            if isinstance(prepared[0],str):
                status.set("不接受配准："+prepared[0]);return
            current=app._latest_camera_packet
            if d is not app._vision_detector or d.footprint is not field or not current or current.capture_key[0]!=p.capture_key[0]:
                status.set("采集条件改变，请重新开始");return
            geo,minimum,rule,estimates=prepared[0]
            if geo and not messagebox.askyesno("核对装夹","相机、镜头、焦距、芯片高度、装夹均与所选参考图一致？",parent=w):
                status.set("装夹未经确认，未开始任务");return
            try:
                s=ObservationStep(field,paths,n,directory,epoch=p.capture_key[0],start_ns=time.perf_counter_ns(),
                                  timeout_s=bound,geometry=geo,min_patch=minimum,rule=rule,estimates=estimates,policy=policy.get())
            except (OSError,ValueError) as exc:status.set(str(exc));return
            app.electrode_event_stream.subscribe(s.receive_electrode_event);app._e1_active=(d,s);d.e1=s;s.start_watchdog()
            selector.configure(state="disabled")
            s.log.put(dict(kind="setup",profile=bundle or None,model=str(app.vision_package_var.get()),device=dev,
                           model_manifest=getattr(getattr(d,"predictor",None),"manifest",None),
                           uncertainty_px=geo.radius if geo else None,min_front_px=minimum,
                           schema="dmf_e1_observations_v1",control_output=False))
            recording=getattr(app,"_recording_vision",None)
            if recording:
                link_recording(app,recording);app._write_recording_vision(recording)
            app.log("已开始只读验收："+str(directory))
        armed()
    buttons=ttk.Frame(w);buttons.pack(padx=8,pady=4,fill="x")
    ttk.Button(buttons,text="开始只读任务",command=start).pack(side="left")
    def end():
        stop(app);status.set("已结束，只读日志已保存");details.set("");selector.configure(state="readonly")
    ttk.Button(buttons,text="结束任务",command=end).pack(side="left",padx=4)
    frame_token=[None]
    def refresh():
        if state["closed"]:return
        active=getattr(app,"_e1_active",None)
        if active:
            d,s=active
            if app._vision_detector is not d or not d.worker.is_alive():
                s.pause("detector_ended");end()
            elif s.lock.acquire(blocking=False):
                try:
                    now=time.perf_counter_ns();g=s.gate
                    age=(now-s.last_ns)/1e6 if s.last_ns is not None else None
                    obs=s.single_row
                    fresh=bool(obs and obs["valid"] and not s.blocked and 0<=now-obs["receive_ns"]<=250_000_000)
                    valid=bool(fresh and obs["switch_selected"])
                    details.set((f"质心 ({obs['x_px']:.1f}, {obs['y_px']:.1f}) px，面积 {obs['area_px']} px²，"
                        f"ρB {obs['rho_b']:.3f}，ηA {obs['eta_a']:.3f}，ηB {obs['eta_b']:.3f}\n"
                        f"距 B {obs['d_b_mm']:.2f} mm，进展 {obs['progress']:.3f}，{obs['state']}，"
                        f"B {'已确认' if obs['b_confirmed'] else '未确认'} ({obs['b_frames']}帧)，"
                        f"C {'已确认' if obs['c_confirmed'] else '未确认'} ({obs['c_frames']}帧)，A: {obs['source_status']}")
                        if fresh else "状态 Unknown：没有可用于空间判定的新鲜、具名且已配准观测")
                    hz=", ".join(f"{k}:{n/max(.001,(now-s.start)/1e9):.1f}" for k,n in s.valid_counts.items())
                    reasons={"registration_missing":"未绑定配准，仅收集候选","awaiting_source_baseline":"等待单滴在 A，且 A 开、B/C 关",
                             "step_deadline":"本步超时，保护暂停","mount_requires_recheck":"装夹位置改变，须重新核对",
                             "collecting_e1_no_validated_rule":"已配准，接触规则待实物验证","evidence_expired":"观测已过期",
                             "identity_uncertain_group_hold":"身份不确定","awaiting_movers":"等待连续接触证据",
                             "all_confirmed_same_frame":"连续接触已确认","transaction_or_interlock":"等待本步回执或有效观测"}
                    reason=s.blocked or s.reason
                    if fresh and not s.blocked:
                        reason=("当前观测越出安全邻域或执行条件未满足" if obs["B_applied"] and not obs["safety_ok"]
                                else "候选策略只读比较" if obs["B_applied"] else "等待本步 B 的执行回执")
                    status.set(f"策略 {s.policy}：{'单步拟就绪' if valid else '不推进'} · {reasons.get(reason,reason)}"
                               f" · 有效 Hz {hz or '—'}"
                               f" · 整组延迟 {round(s.last_age) if s.last_age is not None else '—'} ms")
                    table.delete(*table.get_children())
                    for r in s.rows:
                        diagnostic=r.get("estimated_b_outer_nominal_inner")
                        label={"not_in_contact":"未接触","boundary_uncertain":"边界不确定","sufficient":"证据充分"}[r["contact"]]
                        if not s.geometry and diagnostic:
                            label="外缘外·候选" if not diagnostic[1] else "内缘内·候选" if diagnostic[3] else "边界·候选"
                        if s.geometry and s.min_patch is None and r["pixels"] is not None:
                            _,outer,_,_,front=r["pixels"]
                            label="外缘外·待核" if not outer else "前缘交叠·待核" if front else "边界·待核"
                        table.insert("", "end",values=(r["id"],"/".join(map(str,r["route"])) or "Wait",
                            "可信" if r["task_bound"] and age is not None and age<=250 and not s.blocked else "待核对",
                            label if age is not None and age<=250 and not s.blocked else "无有效观测",
                            g.streak.get(r["id"],(0,))[0] if g else 0,round(age) if age is not None else "—",
                            r["occupied"] if fresh and r["occupied"] is not None else "未知",
                            r.get("identity_reason") or reasons.get(reason,reason)))
                    if s.last_frame and s.last_frame!=frame_token[0]:
                        frame_token[0]=s.last_frame
                        s.log.put(dict(kind="panel_update",key=s.last_frame,now_ns=now,age_ms=age))
                finally:s.lock.release()
        w.after(50,refresh)
    def close():
        state["closed"]=True;stop(app);w.destroy()
    w.protocol("WM_DELETE_WINDOW",close);refresh()
