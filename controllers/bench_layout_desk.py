"""Operator layout editor. Editing and observing never submit electrode changes."""
import json
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from dmf.layout import electrode_id, cell_from_electrode_id as cell
from .bench_layout_plan import KIND, LayoutPlan, decode_pattern, encode_pattern, letter_pattern
from .status_display import StatusDisplay
from .timed_mixing import reminder_ids

MANUAL, CLOCK, SHADOW='人工步进','固定时间','视觉到达（只读）'
VISION='视觉闭环'


class LayoutDesk:
    def __init__(self, app, box):
        self.a=app
        self.goals=set();self.blocks=set();self.plan=None;self.frozen=None
        self.window=None;self.last=None;self.last_packet=None;self.reference=None;self.ref_domain=None;self.generation=0
        self.geometry=None;self.error=''
        self.job=None;self.timer=None;self.visible=False;self.signature=None
        self.shadow_active=False;self.shadow_paused=False;self.shadow_ready=False
        self.detecting=False;self.collector=None;self.ref_pose=None
        self.bg_text=tk.StringVar(box,value='空背景：未记录')
        self.tool=tk.StringVar(box,value='目标');self.mode=tk.StringVar(box,value=VISION)
        self.info=tk.StringVar(box,value='开启右侧相机预览后，核对阵列和供液池。')
        row=ttk.Frame(box);row.pack(fill='x')
        for name in ('目标','障碍'):
            ttk.Radiobutton(row,text=name,value=name,variable=self.tool,
                            command=lambda:app.planning_manual_var.set(False)).pack(side='left')
        presets=ttk.Menubutton(row,text='图案 ▾');presets.pack(side='left',padx=3)
        menu=tk.Menu(presets,tearoff=False);presets.configure(menu=menu)
        for name in ('ZJU','CSE'):menu.add_command(label=f'载入 {name} 实物目标',command=lambda n=name:self.load(n))
        menu.add_separator();menu.add_command(label='打开目标 JSON…',command=self.load)
        menu.add_command(label='保存目标 JSON…',command=self.save)
        menu.add_command(label='清空目标与障碍',command=lambda:self.edit(set(),set()))
        ttk.Button(row,text='自动规划',command=self.build).pack(side='left',padx=2)
        ttk.Label(row,textvariable=self.bg_text,width=18).pack(side='left',padx=3)
        self.record_btn=ttk.Button(row,text='记录',width=5,command=self.capture_reference)
        self.record_btn.pack(side='left')
        row=ttk.Frame(box);row.pack(fill='x')
        self.mode_combo=ttk.Combobox(row,textvariable=self.mode,values=(MANUAL,CLOCK,VISION),state='readonly',width=16)
        self.mode_combo.pack(side='left')
        self.mode.trace_add('write',lambda *_:self.sync_actions())
        ttk.Label(row,text='停留/s').pack(side='left',padx=(6,2))
        self.dwell_box=ttk.Spinbox(row,textvariable=app.open_loop_dwell_var,from_=.1,to=60,increment=.1,width=6)
        self.dwell_box.pack(side='left')
        StatusDisplay(box,self.info,lines=2,bg=app.colors['panel']).pack(fill='x')
        app.main_notebook.bind('<<NotebookTabChanged>>',self.tab,add='+')

    def tab(self,event=None):
        a=self.a
        if event is not None:a.planning_manual_var.set(False)
        self.visible=a.main_notebook.index('current')==1 and a._layout_editor_selected()
        a._sync_readonly_button()
        if self.visible:a._watch_letter()

    def needs_frames(self):
        return self.visible or self.detecting or self.collector is not None or self.shadow_active or self.job is not None or self.owns_task()

    def owns_task(self):
        a=self.a
        return a._timed_mix_owned and a._timed_mix_kind=='open_loop' and getattr(a,'_open_loop_running_kind',None)==KIND

    def observe_geometry(self,packet,domain):
        t=packet.timing
        key=(domain,packet.image_bgr.shape,getattr(t,'sensor_offset_x',None),getattr(t,'sensor_offset_y',None),
             self.a.vision_package_var.get(),self.a._vision_settings['device'])
        if self.geometry is not None and self.geometry!=key:
            self.clear_reference()
            self.a._draw_matrix_canvas()
            self.a.open_loop_status_var.set('相机、取景或分辨率变更，请重新核对空片与规划')
        self.geometry=key

    def invalidate(self):
        self.shadow_ready=False
        self.shadow_active=False
        if (not self.a._timed_mix_owned and isinstance(getattr(self.a,'_open_loop_plan',None),LayoutPlan)):
            self.a._open_loop_plan=None;self.a._open_loop_preview=False
        self.plan=self.frozen=None
        if self.job:self.job.set()
        self.job=None
        if self.timer is not None:self.a.root.after_cancel(self.timer);self.timer=None

    def edit(self,goals,blocks):
        if self.a._timed_mix_owned or self.shadow_active:return
        self.a.planning_manual_var.set(False)
        self.invalidate();self.goals,self.blocks=goals,blocks
        self.a._draw_matrix_canvas()

    def click(self,c):
        a=self.a;i=electrode_id(*c)
        if a._timed_mix_owned:
            if (self.owns_task() and getattr(a._timed_mix,'suspended',False)
                    and getattr(a,'_zju_refill',None) is not None and a._shared_open_loop_manual()):
                if i in self.blocks and i not in a._active_electrode_ids():
                    a.open_loop_status_var.set('已设障碍的电极不可在此点亮');return
                a.manual_toggle_electrode(c,additive=True)
            else:a.open_loop_status_var.set('任务运行或本拍尚未确认；未操作电极')
            return
        if self.shadow_active or i>400:return
        if i in reminder_ids():a.open_loop_status_var.set('固定故障及保护区不可修改');return
        goals,blocks=self.goals.copy(),self.blocks.copy()
        change,other=(goals,blocks) if self.tool.get()=='目标' else (blocks,goals)
        change.symmetric_difference_update({i});other.discard(i);self.edit(goals,blocks)

    def load(self,name=None):
        if self.a._timed_mix_owned:return
        try:
            if name:config=letter_pattern(name)
            else:
                path=filedialog.askopenfilename(parent=self.a.root,filetypes=[('目标图案','*.json')])
                if not path:return
                config=decode_pattern(json.loads(Path(path).read_text(encoding='utf-8-sig')))
            self.edit(*config)
        except (OSError,ValueError) as exc:self.a.open_loop_status_var.set(f'未载入图案：{exc}')

    def save(self):
        try:
            data=encode_pattern(self.goals,self.blocks)
            path=filedialog.asksaveasfilename(parent=self.a.root,defaultextension='.json',filetypes=[('目标图案','*.json')])
            if path:Path(path).write_text(json.dumps(data,indent=2,ensure_ascii=False),encoding='utf8')
        except (OSError,ValueError) as exc:self.a.open_loop_status_var.set(f'未保存图案：{exc}')

    def capture_reference(self):
        from dmf.vision.empty_board import EmptySeries
        a=self.a
        a.planning_manual_var.set(False)
        if a._timed_mix_owned or self.job or self.collector or self.shadow_active or a.camera_recording:
            a.open_loop_status_var.set('请先结束任务或录像再记录空背景');return
        p=a._latest_camera_packet
        if p is None or p.timing is None or not self.live_domain((p.video_id,p.timing.capture_epoch)):
            a.open_loop_status_var.set('请先开启预览，等待真实相机画面');return
        dom=p.video_id,p.timing.capture_epoch
        if not messagebox.askyesno('记录空背景','请确认芯片已装好，核心阵列和所有储液池均未加样。已有样品请取消。',
                                   default='no',parent=a.root):return
        if not self.live_domain(dom) or a._timed_mix_owned or self.shadow_active or a.camera_recording:return
        self.observe_geometry(a._latest_camera_packet,dom)
        self.clear_reference()
        self.collector=EmptySeries(dom,time.perf_counter_ns())
        self.bg_text.set('空背景：采集中')
        a._watch_letter()

    def clear_reference(self, reason=''):
        self.reference=self.ref_domain=self.ref_pose=self.collector=self.last=self.last_packet=None
        self.generation+=1
        self.invalidate()
        if self.window:self.window.rows.clear()
        self.bg_text.set('空背景：需重采' if reason else '空背景：未记录')
        self.record_btn.pack(side='left')
        if reason:self.a.open_loop_status_var.set(reason)

    def accept_background(self, series, image):
        if self.collector is not series or image is None:return
        self.reference=image;self.ref_domain=series.domain;self.ref_pose=series.anchor
        self.collector=None;self.generation+=1
        self.bg_text.set('空背景：已就绪');self.record_btn.pack_forget()
        self.a.open_loop_status_var.set('已记录 8 帧空背景，可以加样；检测不会更新这张背景')

    def toggle_detection(self):
        a=self.a
        if self.owns_task() or self.shadow_active or self.job:
            a.vision_status_var.set('当前规划任务期间保持检测');return
        if not self.detecting and (not a.camera_running or a._latest_camera_packet is None):
            a.vision_status_var.set('请先开启预览，等待真实相机画面');return
        self.detecting=not self.detecting
        self.generation+=1;self.invalidate()
        if self.window:self.window.rows.clear()
        self.last=self.last_packet=None
        a.vision_status_var.set('规划位置检测中，不控制电极' if self.detecting else '检测已停止')
        a._sync_readonly_button();a._watch_letter()

    def live_domain(self,dom):
        a=self.a;p=getattr(a,'_latest_camera_packet',None);t=getattr(p,'timing',None)
        ns=getattr(t,'receive_perf_counter_ns',None)
        return bool(a.camera_running and not a.is_simulation_mode() and ns is not None and
                    0<=time.perf_counter_ns()-ns<=250_000_000 and (p.video_id,t.capture_epoch)==dom)

    def observation(self,dom,frame,stamp,now,result,rect):
        from dmf.vision.live_array_sites import Window
        if self.window is None:self.window=Window()
        self.window.add('desk',dom,frame,stamp,now,result)
        self.last=(dom,stamp,rect)

    def snapshot(self):
        from dmf.vision.live_array_sites import PRESENT,CLEAR,POOLS
        w=self.window
        if not w or not w.valid(time.perf_counter_ns()) or len(w.rows)<5 or not self.live_domain(w.rows[-1][1]):
            raise ValueError('等待同一相机会话的连续五帧')
        states=w.stable()
        if not states:raise ValueError('还没有稳定的电极位置')
        return (w.rows[-1][1],frozenset(i for i in range(1,401) if states.get(i)==PRESENT),
                frozenset(i for i in POOLS if states.get(i)==PRESENT),
                frozenset(i for i in range(1,401) if states.get(i) not in (CLEAR,PRESENT)),self.generation)

    def resume_sites(self,not_before):
        from dmf.vision.live_array_sites import PRESENT,CLEAR
        s=self.snapshot();w=self.window
        if self.frozen is None or (s[0],s[4])!=(self.frozen[0],self.frozen[4]):
            raise ValueError('相机或空片参考不再属于本次规划')
        if w.rows[0][3]<=not_before:return None
        states=w.stable()
        if s[3]:raise ValueError('存在跨格或未确认的核心电极')
        # Do not assign a continuously wet outlet to a newly dispensed droplet.
        return self.last_packet,s[1],states

    def refresh(self):
        self.sync_actions()
        try:s=self.snapshot()
        except ValueError:s=None
        if self.frozen and s and self.frozen!=s and not self.a._timed_mix_owned and not self.shadow_active:
            self.invalidate();self.a._draw_matrix_canvas();self.a.open_loop_status_var.set('现场占据已改变，请重新规划')
        if s!=self.signature:
            self.signature=s
            self.draw_live()
        if s:
            _,drops,pools,unknown,_=s
            msg=(f'场内已定位 {len(drops)} 格 · 有样池 '+('、'.join(map(str,sorted(pools))) or '无')+
                 f' · 不确定格 {len(unknown)} · G4 掩膜＋'+('空片核对' if self.reference is not None else '蓝/深绿对照；其他外观请采集空片'))
        else:msg=(self.error or 'G4：等待连续五帧的新鲜证据，不将未检出当作空格') if getattr(self,'detecting',True) else '请开启检测，核对场内液滴和有样储液池'
        msg+=f'\n目标 {len(self.goals)} · 障碍 {len(self.blocks)}'
        if self.plan:msg+=f' · 路线 {len(self.plan.routes)} · {self.plan.length-1} 步'
        if self.info.get()!=msg:self.info.set(msg)
        if self.shadow_active and not self.shadow_paused:
            now=time.perf_counter_ns()
            was_ready=getattr(self,'shadow_ready',False)
            self.shadow_ready=False
            def status(text):
                if self.a.open_loop_status_var.get()!=text:self.a.open_loop_status_var.set(text)
                if was_ready and not self.shadow_ready:self.sync_actions()
            if was_ready:self.shadow_wait_since=now
            if not was_ready and now-getattr(self,'shadow_wait_since',self.shadow_since)>20_000_000_000:
                self.shadow_paused=True;self.a.open_loop_status_var.set('视觉只读：20 秒未获得完整证据，已暂停');return
            if not s or (s[0],s[4])!=(self.frozen[0],self.frozen[4]) or self.window.rows[0][3]<=self.shadow_since:
                status('等待本拍新鲜画面，不能走下一拍');return
            positions=self.plan.positions_at(self.shadow_index)
            expected=set(positions.values())
            if not expected or len(expected)!=len(positions):
                status('本拍位置缺失或重叠，不能走下一拍');return
            ctx=(id(self.plan),self.shadow_index,self.shadow_since,'视觉核对')
            observer=getattr(self.a,'_letter_observer',None)
            if not observer:
                status('等待检测结果，不能走下一拍');return
            body=observer.body_review.states(ctx,s[0],now)
            ready={b for n,b in positions.items() if n in body and body[n]['b']==b and body[n]['step_ready']}
            outlets={i for i in expected if i>400}
            if outlets:
                # Wet outlets do not prove a separated droplet. At phase zero only,
                # verify supply readiness, separately from core-cell arrival.
                from .zju_global import THROATS
                supplied={t for p,t in THROATS.items() if p in s[2] and t in self.plan.run_outlets}
                if self.shadow_index or not outlets<=supplied:
                    text='出口仍连池或供液未确认，不能判定独立液滴到位'
                    status(text)
                    return
            if not (expected-outlets)<=ready:
                missing=sorted(expected-outlets-ready)
                status('本拍等待复核：'+ '、'.join(map(str,missing))+'；未切电极');return
            if self.shadow_index+1<self.plan.length and (s[1]-expected or s[3]-expected):
                text='本拍目标已核对；场内另有液滴或不确定格，下一拍仍保持'
                status(text)
                return
            k=self.shadow_index
            if k+1==self.plan.length:
                self.invalidate()
                self.a._draw_matrix_canvas()
                self.a.open_loop_status_var.set(f'终拍 {k}：{len(expected)} 个目标到位，无下一格；只读结束，未切电极')
            else:
                self.shadow_ready=True
                status(f'第 {k} 拍全部已核对，可以走下一拍（仅提示，未切电极）')
            self.sync_actions()

    def pause_shadow(self):
        self.shadow_paused=not self.shadow_paused;self.shadow_since=time.perf_counter_ns()
        self.shadow_ready=False;self.shadow_wait_since=self.shadow_since
        self.a.open_loop_status_var.set('只读核对已暂停' if self.shadow_paused else f'只读重新核对第 {self.shadow_index} 拍')

    def sync_actions(self):
        if not hasattr(self,'start_btn'):return
        a=self.a;mode=self.mode.get();owned=self.owns_task()
        seq=a._timed_mix if owned else None
        idle=not a._timed_mix_owned and not self.shadow_active
        unlocked=bool(owned and getattr(seq,'layout_mode_selectable',False) and not seq.suspended
                      and not seq.pending and a._timed_mix_worker is None)
        initial=bool(idle and self.plan and not self.job and self.detecting)
        running=bool(owned and seq.running and not seq.suspended and seq.pending is None
                     and not getattr(seq,'pause_after_phase',False) and not seq.clock_enabled
                     and seq.operator_next is None and a._timed_mix_worker is None
                     and seq.transfer_ack_at is None and 0<seq.index<seq.plan.length)
        def update(widget,**values):
            if any(str(widget.cget(k))!=v for k,v in values.items()):widget.config(**values)
        update(self.mode_combo,state='readonly' if idle or unlocked else 'disabled')
        update(self.dwell_box,state='normal' if idle and mode!=VISION else 'disabled')
        allowed=(MANUAL,CLOCK) if unlocked else (MANUAL,CLOCK,VISION)
        if tuple(self.mode_combo['values'])!=allowed:self.mode_combo.config(values=allowed)
        visual_available=idle and not self.job and not self.collector and mode==VISION
        update(self.start_btn,text=('开始视觉执行' if mode==VISION else '继续定时' if mode==CLOCK and owned else '开始执行'),
               state='normal' if (visual_available
                                  or (initial and mode==CLOCK) or (running and unlocked and mode==CLOCK)) else 'disabled')
        update(a.bench_step_btn,state='normal' if mode==MANUAL and (initial or running) else 'disabled')
        if self.shadow_active:update(a.bench_pause_btn,text='恢复' if self.shadow_paused else '暂停')
        elif not owned:update(a.bench_pause_btn,text='暂停')

    def step(self):
        a=self.a
        if self.mode.get()!=MANUAL or self.shadow_active:return False
        if a._timed_mix_owned:
            if not self.owns_task() or a._timed_mix.clock_enabled:return False
            ok=a.step_open_loop()
            if ok:a._timed_mix.layout_mode_selectable=False
            return ok
        return self._launch(manual=True)

    def _launch(self,*,manual):
        if (self.job or not self.detecting or self.a.open_loop_kind_var.get()!=KIND or
                not self.plan or self.shadow_active):
            self.a.open_loop_status_var.set('请先开启检测并自动规划当前布局');return False
        return self.a.start_open_loop(manual=manual)

    def draw_live(self):
        a=self.a;c=getattr(a,'path_canvas',None)
        if c is None:return
        c.delete('layout_live')
        if not self.signature or not a._layout_editor_selected():return
        old=a.matrix_canvas;a.matrix_canvas=c
        try:
            left,top,_,_,pitch=a._grid_geometry()
            def center(i):
                r,col=cell(i)
                if i>400:return a._cell_center_on_canvas((r,col))
                return left+(col+.5)*pitch,top+(r+.5)*pitch
            for i in self.signature[1]|self.signature[2]:
                x,y=center(i);r=max(2,pitch*.28)
                c.create_oval(x-r,y-r,x+r,y+r,fill='#146d70',outline='white',tags='layout_live')
            for i in self.signature[3]:
                x,y=center(i);r=pitch*.35
                c.create_rectangle(x-r,y-r,x+r,y+r,outline='#cd7637',dash=(2,2),tags='layout_live')
        finally:a.matrix_canvas=old

    def draw(self):
        a=self.a
        for i in self.blocks:a._draw_cell(cell(i),fill='#7a8085',outline='#373e43')
        for i in self.goals:a._draw_cell(cell(i),fill='',outline='#62933d',width=2)
        plan=a._timed_mix.plan if self.owns_task() else self.plan
        if plan:
            for j,route in enumerate(plan.routes.values()):
                line=[]
                for i in route:
                    if i and (not line or line[-1]!=cell(i)):line.append(cell(i))
                if len(line)>1:a._draw_path_arrow(line,a.multi_droplet_colors[j%len(a.multi_droplet_colors)])
        self.draw_live()

    def build(self):
        a=self.a
        a.planning_manual_var.set(False)
        if a._timed_mix_owned or self.shadow_active or self.job:return
        if not self.detecting or self.collector:
            a.open_loop_status_var.set('请完成空背景采集（如需），再开启检测');return
        try:
            s=self.snapshot()
            if not self.goals:raise ValueError('先点选目标电极或载入图案')
        except ValueError as exc:a.open_loop_status_var.set(str(exc));return
        if self.reference is None:
            if not messagebox.askyesno('未采集本装夹空片',
                    '仅在场内所有样品均为已核对的蓝色或深绿色时继续。红、白、透明或未知样品请取消，先建立空片参考。继续按蓝/深绿规划？',
                    default='no',parent=a.root):return
            try:s=self.snapshot()
            except ValueError as exc:a.open_loop_status_var.set(str(exc));return
        self.invalidate();self.job=cancel=Event();q=Queue()
        a.open_loop_kind_var.set(KIND);a.on_open_loop_kind_changed()
        args=dict(core=sorted(s[1]),pools=sorted(s[2]),unknown=sorted(s[3]),goals=sorted(self.goals),blocks=sorted(self.blocks))
        initial_frame=self.window.rows[-1][2]
        a.open_loop_status_var.set('正在按现场位置规划…')
        def worker():
            try:
                with subprocess.Popen([sys.executable,'-X','utf8','-m','controllers.bench_layout_plan'],
                        cwd=Path(__file__).resolve().parents[1],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,text=True,encoding='utf8',creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as proc:
                    payload=json.dumps(args);deadline=time.monotonic()+120
                    try:
                        while not cancel.is_set() and time.monotonic()<deadline:
                            try:out,err=proc.communicate(payload,timeout=.15);break
                            except subprocess.TimeoutExpired:payload=None
                        else:raise ValueError('规划取消或超时')
                        if proc.returncode:raise ValueError(err.strip() or '规划失败')
                        routes,held=json.loads(out);q.put((LayoutPlan(routes,frozenset(held),frozenset(),run_outlets=frozenset(held)),''))
                    finally:
                        if proc.poll() is None:proc.kill();proc.communicate()
            except Exception as exc:q.put((None,str(exc)))
        Thread(target=worker,daemon=True).start()
        result=[]
        def finish():
            self.timer=None
            if self.job is not cancel:return
            if not result:
                try:p,error=q.get_nowait()
                except Empty:self.timer=a.root.after(60,finish);return
                if error:self.job=None;a.open_loop_status_var.set(error);return
                result.extend((p,time.monotonic()+5))
            try:current=self.snapshot()
            except ValueError:current=None
            if current==s and self.window.rows[-1][2]>initial_frame and not a._timed_mix_owned and a.open_loop_kind_var.get()==KIND:
                self.job=None;self.plan=result[0];self.frozen=s;a._draw_matrix_canvas()
                a.open_loop_status_var.set('路线已用新帧核对；请检查目标、故障及实际场内位置，再开始')
            elif time.monotonic()>=result[1] or (current is not None and current!=s):
                self.job=None;a.open_loop_status_var.set('规划后现场未能复核，方案未启用')
            else:self.timer=a.root.after(60,finish)
        finish()

    def checked(self):
        if not self.plan or self.snapshot()!=self.frozen:raise ValueError('现场起点已改变或过期，请重新规划')
        d,core,pools,unknown,gen=self.frozen
        return self.plan,dict(domain=d,core=sorted(core),visible_pools=sorted(pools),blocked_uncertain=sorted(unknown),
            goals=sorted(self.goals),obstacles=sorted(self.blocks),frame=self.window.rows[-1][2],reference_generation=gen,
            rule='bench_local_sites_v2',background='empty_reference_v1' if self.reference is not None else 'blue_darkgreen',
            model_package=self.a.vision_package_var.get())

    def start(self):
        a=self.a
        if getattr(self,'shadow_active',False):
            if self.mode.get()!=SHADOW or self.shadow_paused:return False
            self.refresh()  # Recheck at click time as well as on the preview timer.
            if not self.shadow_active or self.shadow_paused or not self.shadow_ready:return False
            self.shadow_index+=1;self.shadow_since=time.perf_counter_ns()
            self.shadow_ready=False;self.shadow_wait_since=self.shadow_since
            a.open_loop_status_var.set(f'只读核对第 {self.shadow_index} 拍；未切电极')
            self.sync_actions();return True
        if self.mode.get()==MANUAL:return False
        if a._timed_mix_owned:
            seq=a._timed_mix
            def ready():
                return (self.owns_task() and a._timed_mix is seq and a.is_connected and not a.hardware_state_uncertain
                        and not a._timed_mix_disconnect_requested and not a._timed_mix_release_requested
                        and self.mode.get()==CLOCK and seq.running and not seq.suspended and seq.pending is None
                        and getattr(seq,'layout_mode_selectable',False)
                        and not getattr(seq,'pause_after_phase',False)
                        and seq.transfer_ack_at is None and seq.operator_next is None and 0<seq.index<seq.plan.length
                        and a._timed_mix_worker is None and not a._open_loop_state_rejection(seq.plan.active_at(seq.index-1)))
            if not ready():a.open_loop_status_var.set('请先完成当前拍、恢复保持并选择固定时间');return
            if not getattr(seq,'clock_enabled',False) and messagebox.askyesno('继续定时推进',
                    f'从已核对的第 {seq.index-1} 拍继续；每拍至少 {seq.dwell_s:g} 秒，按时间推进而非视觉到达。',default='no',parent=a.root) and ready():
                seq.deadline=time.monotonic()+seq.dwell_s;seq.clock_enabled=True;seq.layout_mode_selectable=False
                a._open_loop_journal.step('operator_enabled_clock',seq.index-1,seq.active_id,seq.plan.positions_at(seq.index-1))
            return
        if self.mode.get()==VISION:
            a.planning_manual_var.set(False)
            if self.job or self.collector:return False
            if not self.detecting:
                if getattr(a,'_vision_detector',None) is not None:
                    a.open_loop_status_var.set('其他检测正在用相机，请先停止该检测后再核对');return False
                self.toggle_detection()
                a.open_loop_status_var.set('已开启规划检测；请选目标并自动规划' if self.detecting
                                           else '请先开启右侧预览，等相机出现新画面再核对')
                return False
            if self.plan is None:
                if not self.goals:
                    a.open_loop_status_var.set('请在画布选目标或载入图案，再点自动规划');return False
                self.build();return False
            try:self.checked()
            except ValueError as exc:a.open_loop_status_var.set(str(exc));return
            return a.start_open_loop(manual=False,visual=True)
        if self.mode.get()==CLOCK:return self._launch(manual=False)
        return False
