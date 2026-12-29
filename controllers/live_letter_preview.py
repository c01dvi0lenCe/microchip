"""A real-camera observer and an isolated CSE simulation, neither can send commands."""
import csv
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from queue import Empty,Queue
from threading import Event,Thread
import time
import tkinter as tk
from tkinter import ttk

from dmf.layout import cell_from_electrode_id as cell
from dmf.vision.live_array_sites import AGE_NS,CLEAR,POOLS,PRESENT,RULE_VERSION,SPANNING,UNKNOWN,Window,measure,rectify
from dmf.vision.phase_sites import PhaseSites
from dmf.vision.phase_body_contact import CopperReference, PhaseReview, destinations, inspect_sites, review_cohort, EDGE
from .timed_mixing import reminder_ids
from .cse_simulation import BENCH_KINDS,isolated_plan
from .status_display import StatusDisplay
from .zju_global import GlobalPlan,THROATS


def export_preview(plan,root,source,letter='CSE',bench=False):
    folder=Path(root)/datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    folder.mkdir(parents=True,exist_ok=False)
    data=dict(simulation_only=not bench,purpose='bench_plan_not_executed' if bench else 'simulation',
              pattern=letter,hardware_output=False,evidence=source,
              capacity_is_assumed=True,initial_core=('empty_core_required_operator_check' if bench else 'empty_simulation_not_observed'),
              allocation=dict(Counter(p[0] for p in plan.pulls.values())),
              frames=plan.length,routes={k:list(v) for k,v in plan.routes.items()})
    (folder/f'{letter}.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf8')
    with (folder/'逐拍位置.csv').open('x',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['计划拍' if bench else '模拟拍',*plan.routes])
        for k in range(plan.length):
            poses=plan.positions_at(k);w.writerow([k,*(poses.get(d,'') for d in plan.routes)])
    return folder


def observe(app,open_window=False,letter='CSE',bench=False):
    watch=getattr(app,'_letter_observer',None)
    if watch is None:
        watch=app._letter_observer=LiveObserver(app)
    if open_window:watch.open(letter,bench)
    if watch.timer is None:watch.tick()


def observe_core(app):
    watch=getattr(app,'_letter_observer',None)
    if watch is None:watch=app._letter_observer=LiveObserver(app)
    watch.open_core()
    if watch.timer is None:watch.tick()


class LiveObserver:
    def __init__(self,app,*,censored_cells=()):
        self.app=app;self.timer=self.win=None
        self.q=Queue();self.busy=False;self.key=None
        self.pools=Window();self.pose=Window()
        self.plan=None;self.k=0;self.planning=None;self.playing=False
        self.result_text='';self.pose_context=None
        self.play_timer=self.build_timer=None
        self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='letter-vision')
        self.cancel_build=None;self.ui_values={}
        self.bench_candidate=None;self.letter='CSE';self.bench=False
        self.bench_display_plan=None
        self.core_panel=None
        self.layout_model=None;self.layout_model_key=None;self.layout_model_error=''
        self.phase_sites=PhaseSites()
        self.body_review=PhaseReview()
        self.copper=CopperReference()
        self.censored_cells=tuple(censored_cells)
        self.phase_generation=None

    def layout_sites(self,rect,ref,appearance,key,image,transform,stamp,targets,frame,inspect=None):
        from dmf.vision.native_inference import NativeTileG4Predictor
        from dmf.vision.bench_g4_sites import phase_measure
        from dmf.vision.bench_reference import reference_sites
        if self.layout_model_key!=key:
            self.layout_model_key=key;self.layout_model=None;self.layout_model_error=''
            try:self.layout_model=NativeTileG4Predictor(key[0],device=key[1],batch_size=1)
            except Exception as exc:self.layout_model_error=str(exc)
        if self.layout_model is None:raise ValueError('G4 模型不可用：'+self.layout_model_error)
        if ref is not None:appearance=reference_sites(rect,ref)
        return phase_measure(rect,image,transform,self.layout_model,appearance,targets=targets,
                             frame=frame,deadline=stamp+180_000_000,inspect=inspect)

    def open_core(self):
        from .core_position_preview import CorePositionPreview
        if self.core_panel is not None:self.core_panel.win.lift();return
        a=self.app
        self.core_panel=CorePositionPreview(a.root,lambda:a._latest_camera_packet if
            a.camera_running and not a.is_simulation_mode() else None,self.close_core)

    def close_core(self):
        if self.core_panel is not None:
            panel,self.core_panel=self.core_panel,None
            panel.win.destroy()

    def checked_bench(self,letter):
        if letter=='自由布局':return self.app.layout_desk.checked()
        candidate=self.bench_candidate
        if not candidate or candidate[0]!=letter:raise ValueError('请先按本次实时供液池规划所选字形')
        _,plan,evidence=candidate
        a=self.app;now=time.perf_counter_ns()
        packet=a._latest_camera_packet
        t=getattr(packet,'timing',None);ns=getattr(t,'receive_perf_counter_ns',None)
        if (a.is_simulation_mode() or not a.camera_running or ns is None or not 0<=now-ns<=AGE_NS
                or (packet.video_id,t.capture_epoch)!=evidence['domain'] or not self.pools.valid(now)
                or self.pools.rows[-1][1]!=evidence['domain'] or self.pools.stable()!=evidence['pool_states']):
            raise ValueError('实物相机或供液池尚未重新确认，不可启动')
        return plan,dict(evidence,start_check_sdk_frames=[self.pools.rows[0][2],self.pools.rows[-1][2]])

    def show(self,key,value,apply):
        if self.ui_values.get(key)!=value:
            apply(value);self.ui_values[key]=value

    def close(self):
        if self.cancel_build is not None:self.cancel_build.set()
        self.ui_values.clear()
        self.playing=False;self.planning=None;self.plan=None
        for timer in (self.play_timer,self.build_timer):
            if timer is not None:self.app.root.after_cancel(timer)
        self.play_timer=self.build_timer=None
        if self.win is not None:
            w,self.win=self.win,None
            w.destroy()

    def shutdown(self):
        desk=getattr(self.app,'layout_desk',None)
        if desk:desk.invalidate()
        self.close_core();self.close()
        if self.timer is not None:self.app.root.after_cancel(self.timer)
        self.timer=None
        self.pool.shutdown(wait=False,cancel_futures=True)

    def hardware_step(self):
        a=self.app;s=a._timed_mix
        if getattr(s,'visual_enabled',False) and (not a._timed_mix_owned or not s.running):
            return None
        if (not isinstance(getattr(s,'plan',None),GlobalPlan) or a.is_simulation_mode()
                or a._timed_mix_kind!='open_loop' or s.plan is not a._open_loop_plan
                or not (a._timed_mix_owned or s.complete)):return None
        if (not a.is_connected or a.hardware_state_uncertain or s.suspended or s.pending is not None
                or a._timed_mix_disconnect_requested or a._timed_mix_release_requested
                or s.transfer_ack_at is not None or not s.index or a._timed_mix_worker is not None
                or a._open_loop_state_rejection(s.plan.active_at(s.index-1))):return (s,None,0)
        return (s,s.index-1,getattr(a,'_zju_applied_ns',0))

    def context(self,hw):
        if hw is not None:
            s,k,ns=hw
            if k is None or not ns:return None,(),0
            return (s,k,ns,'实物'),tuple(s.plan.positions_at(k).values()),ns
        if self.win is not None and self.plan is not None:
            return (id(self.plan),self.k,self.selected_ns,'模拟对照'),tuple(self.plan.positions_at(self.k).values()),self.selected_ns
        return None,(),0

    def tick(self):
        self.timer=None
        a=self.app;status=a.open_loop_live_status_var
        hw=self.hardware_step()
        desk=getattr(a,'layout_desk',None)
        desk=desk if desk and desk.needs_frames() else None
        generation=desk.generation if desk else None
        if self.phase_generation!=generation:
            self.phase_sites.reset();self.body_review.reset();self.phase_generation=generation
        if self.win is None and hw is None and not self.bench_candidate and self.core_panel is None and not desk:
            self.show('status','',status.set);self.pools.rows.clear();self.pose.rows.clear()
            # Drain any last job before allowing a later observer to reuse it.
            if not self.busy:return
        context,targets,after=self.context(hw)
        task_plan=hw[0].plan if desk and hw and context else None
        if desk and desk.shadow_active and not desk.shadow_paused and desk.plan is not None:
            after=desk.shadow_since
            context=(id(desk.plan),desk.shadow_index,after,'视觉核对')
            targets=tuple(desk.plan.positions_at(desk.shadow_index).values())
            task_plan=desk.plan
        tasks=destinations(task_plan.routes,context[1]) if task_plan is not None else {}
        if context!=self.pose_context:
            self.pose.rows.clear();self.phase_sites.reset();self.body_review.reset();self.pose_context=context
        p=a._latest_camera_packet
        live=a.camera_running and not a.is_simulation_mode() and p is not None
        timing=getattr(p,'timing',None) if live else None
        stamp=getattr(timing,'receive_perf_counter_ns',None)
        frame=getattr(timing,'capture_frame_id',None)
        domain=(p.video_id,getattr(timing,'capture_epoch',None)) if live else None
        now=time.perf_counter_ns()
        live=(live and stamp is not None and frame is not None and domain[1] is not None
              and 0<=now-stamp<=AGE_NS)
        if desk and live:desk.observe_geometry(p,domain)
        try:
            stamp0,n0,dom,ctx,got,err=self.q.get_nowait()
        except Empty:pass
        else:
            self.busy=False
            if err or not live or dom!=domain or not 0<=now-stamp0<=AGE_NS:
                self.phase_sites.reset();self.body_review.reset()
                self.pools.rows.clear();self.pose.rows.clear()
                if self.core_panel:self.core_panel.evidence.rows.clear()
                self.result_text=err or '相机结果过期'
            else:
                pools,sites=got[:2]
                desk_ok=False
                if desk and len(got)>2 and got[3]==desk.generation:
                    rect,_,dp,ds,source,why,series,background,invalid,hints,skipped,body=got[2:]
                    desk.error=why
                    if invalid:
                        desk.clear_reference(why)
                    elif series is not None:
                        desk.accept_background(series,background)
                    elif not why and desk.detecting:
                        desk.observation(dom,n0,stamp0,now,{**dp,**ds},rect)
                        desk.last_packet=source;desk_ok=True
                        if ctx==context and ctx is not None and stamp0>after:
                            self.phase_sites.add(ctx,dom,targets,n0,stamp0,time.perf_counter_ns(),after,
                                {i:ds.get(i,UNKNOWN) for i in targets if i not in skipped},hints)
                            self.body_review.add(ctx,dom,n0,stamp0,time.perf_counter_ns(),after,body)
                    if not desk_ok:self.phase_sites.reset();self.body_review.reset()
                    if not desk_ok and not invalid and series is None:
                        if desk.window:desk.window.rows.clear()
                        desk.last=(dom,stamp0,rect)
                    if desk.shadow_active or (hw and desk.owns_task()):
                        sites={**sites,**ds}
                elif desk:self.phase_sites.reset();self.body_review.reset()
                if self.core_panel and stamp0>=self.core_panel.opened and len(sites)>=400:
                    self.core_panel.evidence.add('core',dom,n0,stamp0,now,
                        {k:sites[k] for k in range(1,401)})
                self.pools.add('pools',dom,n0,stamp0,now,pools)
                desk_ok=not (desk and (desk.shadow_active or (hw and desk.owns_task()))) or desk_ok
                if ctx==context and ctx is not None and stamp0>after and desk_ok:
                    sites={k:sites[k] for k in targets}
                    self.pose.add(ctx,dom,n0,stamp0,now,sites)
                    journal=a._open_loop_journal
                    if ctx[-1]=='实物' and journal is not None:
                        stable=self.pose.stable()
                        if desk and desk.owns_task():
                            stable={i:v for i,v in stable.items() if v!=PRESENT}
                            stable.update(dict.fromkeys(self.phase_sites.ready_sites(ctx,dom,time.perf_counter_ns()),PRESENT))
                        journal.visual_positions(ctx[1],after,dom[1],n0,stamp0,now,sites,stable,
                                                 body=self.body_review.states(ctx,dom,time.perf_counter_ns()))
                self.result_text=''
        if not live or (self.pools.rows and self.pools.rows[-1][1]!=domain):
            self.phase_sites.reset();self.body_review.reset()
            self.pools.rows.clear();self.pose.rows.clear()
            if self.core_panel:self.core_panel.evidence.rows.clear()
        if desk:
            if not a.camera_running:
                if desk.collector or desk.reference is not None:
                    desk.clear_reference('预览已结束，请在新会话记录空背景')
                if desk.detecting:
                    desk.detecting=False;desk.generation+=1;a._sync_readonly_button()
            if desk.collector and now-desk.collector.start>3_000_000_000:
                desk.clear_reference('三秒内未取得 8 个稳定的新帧，请重采空背景')
            if not live or self.result_text or (desk.last and desk.last[0]!=domain):
                if desk.window:desk.window.rows.clear()
                desk.last=None
            if desk.reference is not None and live and domain!=desk.ref_domain:
                desk.clear_reference('预览会话已改变，请重新记录空背景')
            desk.refresh()
        if self.core_panel:self.core_panel.refresh(now)
        if live and not self.busy and self.key!=(domain,frame) and (self.win is not None or context or self.bench_candidate or self.core_panel or
                (desk and (desk.detecting or desk.collector is not None))):
            self.key=domain,frame;self.busy=True
            ref=desk.reference if desk else None
            generation=desk.generation if desk else None
            series=desk.collector if desk else None
            ref_pose=desk.ref_pose if desk else None
            detect=desk is not None and desk.detecting
            key=(a.vision_package_var.get(),a._vision_settings['device']) if desk else None
            unavailable=('其他只读检测正在使用模型，规划识别已等待' if desk and a._vision_detector is not None else
                         getattr(a,'_vision_config_error',''))
            cohort=review_cohort(tasks,frame)
            previous=self.body_review.states(context,domain,now)
            renew=self.body_review.due(previous,stamp)
            def work(image,ns,num,dom,ctx,ids,source,required,task_map,cohort,previous,renew):
                try:
                    if desk:
                        try:rect,transform=rectify(image,with_transform=True)
                        except ValueError as exc:
                            if series or ref is not None:
                                self.q.put((ns,num,dom,ctx,({},{},None,generation,{},{},source,
                                    str(exc)+'；请在未加样时重采空背景',series,None,True,{},set(),{}),''))
                                return
                            raise
                    else:rect=rectify(image)
                    pools,sites=measure(rect,ids)
                    got=(pools,sites)
                    if desk:
                        from dmf.vision.empty_board import BackgroundMismatch,check_pose,pose
                        dp,ds,why,background,invalid={},{},unavailable,None,False
                        hints,skipped,body={},set(),{}
                        try:
                            if series is not None:
                                background=series.add(dom,num,ns,rect,transform)
                            elif detect and not why:
                                if ref_pose is not None:check_pose(ref_pose,pose(transform))
                                def inspect(parts,hint,sites):
                                    self.copper.prepare((dom,generation),rect,transform,parts,hint,ref,source=image,
                                                        deadline=ns+180_000_000)
                                    # When there is time, fully recheck even the off-cohort sites.
                                    limited=time.perf_counter_ns()>=ns+180_000_000
                                    body.update(inspect_sites(parts,hint,sites,task_map,self.copper,self.censored_cells,
                                                              cohort=cohort if limited else None,previous=previous,renew=renew))
                                dp,ds,hints,skipped=self.layout_sites(rect,ref,(pools,sites),key,image,transform,ns,required,num,inspect)
                        except ValueError as exc:
                            why=str(exc);invalid=series is not None or isinstance(exc,BackgroundMismatch)
                        got+=(rect,generation,dp,ds,source,why,series,background,invalid,hints,skipped,body)
                    self.q.put((ns,num,dom,ctx,got,''))
                except Exception as exc:self.q.put((ns,num,dom,ctx,None,str(exc)))
            ids=set(targets).union(range(1,401)) if self.core_panel or desk else targets
            if desk:ids.update(THROATS.values())
            priority=tuple(t[0] for n,t in tasks.items() if n in cohort or n in renew or
                           not previous.get(n,{}).get('step_ready')) if tasks else targets
            self.pool.submit(work,p.image_bgr,stamp,frame,domain,context,ids,p,priority,tasks,cohort,previous,renew)
        stable=self.pose.stable() if self.pose.valid(now) else {}
        if desk and (desk.owns_task() or desk.shadow_active):
            stable={i:v for i,v in stable.items() if v!=PRESENT}
            stable.update(dict.fromkeys(self.phase_sites.ready_sites(context,domain,time.perf_counter_ns()),PRESENT))
        def ids(values):return '、'.join(map(str,sorted(values))) or '无'
        if not live:msg='等待实物相机新帧（不需要录像或拍照）'
        elif self.result_text:msg=self.result_text
        elif context:
            pending=set(targets)-set(stable)
            missing={i for i,v in stable.items() if v==CLEAR}
            spanning={i for i,v in stable.items() if v==SPANNING}
            seen={i for i,v in stable.items() if v==PRESENT}
            kind='目标格可见' if hw or (desk and desk.shadow_active) else '模拟目标位可见'
            msg=(f'{context[-1]}第 {context[1]} 拍：{kind} {len(seen)}/{len(set(targets))}；'
                 +('；'.join(label+ids(sites) for label,sites in
                    [('未到 ',missing),('覆盖但跨格 ',spanning),('待确认 ',pending)] if sites)
                    or '全部目标位置连续可见'))
            if desk and tasks:
                detail=self.body_review.states(context,domain,time.perf_counter_ns())
                core={n for n,(b,_,_) in tasks.items() if b<=400}
                wait=[tasks[n][0] for n in core if not detail.get(n,{}).get('arrived')]
                upcoming=[n for n,(_,c,_) in tasks.items() if c is not None]
                touching=[tasks[n][2] for n in upcoming if detail.get(n,{}).get('contact_confirmed')]
                edge=[tasks[n][2] for n in upcoming if detail.get(n,{}).get('contact')==EDGE]
                unknown=sum(detail.get(n,{}).get('contact',UNKNOWN)==UNKNOWN for n in upcoming)
                ready=sum(detail.get(n,{}).get('step_ready',False) for n in upcoming)
                msg=(f'第 {context[1]} 拍：本格主体到位 {len(core)-len(wait)}/{len(core)}'
                     +('；待确认 '+ids(wait) if wait else '')
                     +(f'；可接续 {ready}/{len(upcoming)}；下一电极已确认接触 '+ids(touching)+('；边界不确定 '+ids(edge) if edge else '')
                       +(f'；缺少接触证据 {unknown}' if unknown else '')
                       if upcoming else '；无下一格，只判断到位'))
        else:msg='等待本拍保持回执' if hw else '仅观察储液池，尚无当前拍'
        self.show('status',('本拍核对：'+msg) if hw or (desk and desk.shadow_active) else '',status.set)
        if self.bench_candidate:
            _,_,e=self.bench_candidate
            if ((live and domain!=e['domain']) or any(e['pool_states'][i]!=s for i,s in
                    (self.pools.stable() if self.pools.valid(now) else {}).items())):
                self.bench_candidate=None
                if not a._timed_mix_owned:
                    if a._open_loop_plan is self.bench_display_plan:
                        a._open_loop_plan=None;a._open_loop_preview=False;a._draw_matrix_canvas()
                    a.open_loop_status_var.set('供液状态或相机会话已变，请重新规划字形')
        if self.win is not None:
            ps=self.pools.stable() if self.pools.valid(now) else {}
            if self.plan is not None and ((live and domain!=self.plan_domain) or
                    any(s!=self.plan_pools[i] for i,s in ps.items())):
                self.playing=False;self.plan=None;self.canvas.delete('all')
                self.play_btn.config(state='disabled',text='播放模拟');self.slider.config(state='disabled')
                self.info.set('相机会话或供液状态已改变，请重新规划。')
            if self.plan is not None:
                usable=live and ps==self.plan_pools
                def enable(ok):
                    if not ok:self.playing=False;self.play_btn.config(text='播放模拟')
                    self.play_btn.config(state='normal' if ok else 'disabled')
                    self.slider.config(state='normal' if ok else 'disabled')
                    self.info.set(self.summary+('' if ok else '（实时证据不足，已暂停预演）'))
                self.show('plan_live',usable,enable)
            def pool_text(i):
                if i in ps:return ps[i]
                if self.pools.valid(now) and len(self.pools.rows)>=5 and all(row[4].get(i)==UNKNOWN for row in self.pools.rows):
                    return '颜色/覆盖不确定'
                return '待确认'
            self.show('pools','   '.join(f'{i}：{pool_text(i)}' for i in POOLS),self.pool_label.set)
            self.show('stage',msg,self.stage_label.set)
            self.show('can_build',self.planning is None and len(ps)==8 and any(ps[i]==PRESENT for i in THROATS),
                      lambda ok:self.plan_btn.config(state='normal' if ok else 'disabled'))
        self.timer=a.root.after(25,self.tick)

    def open(self,letter='CSE',bench=False):
        if (letter,bench)!=(self.letter,self.bench):self.close()
        self.letter,self.bench=letter,bench
        if self.win is not None:self.win.lift();return
        self.plan=None;self.k=0
        w=self.win=tk.Toplevel(self.app.root);w.title(f'{letter} 视觉选池与'+('实物路径规划' if bench else '模拟规划'))
        box=ttk.Frame(w,padding=10);box.pack(fill='both',expand=True)
        self.pool_label=tk.StringVar(w,value='等待实时预览')
        self.stage_label=tk.StringVar(w);self.info=tk.StringVar(w,value=(
            '实物路线按空核心阵列规划；规划不通电，启动前须核对芯片已清场。' if bench else
            '按上位机方向装夹；模拟从空阵列开始，不代表实物阵列为空。'))
        w.minsize(min(740,w.winfo_screenwidth()-40),1)
        background=ttk.Style(w).lookup('TFrame','background') or w.cget('background')
        for var,lines in ((self.pool_label,2),(self.stage_label,2),(self.info,3)):
            StatusDisplay(box,var,lines,bg=background).pack(fill='x',pady=2)
        row=ttk.Frame(box);row.pack(fill='x')
        self.plan_btn=ttk.Button(row,text=f'按实时供液池规划 {letter}',command=self.build,state='disabled')
        self.plan_btn.pack(side='left')
        self.play_btn=ttk.Button(row,text='播放模拟',command=self.play,state='disabled');self.play_btn.pack(side='left')
        self.slider=tk.Scale(row,from_=0,to=1,orient='horizontal',label='模拟拍',length=280,
                             command=self.select,state='disabled')
        self.slider.pack(side='left')
        self.size=min(528,max(300,w.winfo_screenheight()-280))
        self.canvas=tk.Canvas(box,width=self.size,height=self.size,bg='white',highlightthickness=0);self.canvas.pack()
        w.protocol('WM_DELETE_WINDOW',self.close)

    def build(self):
        now=time.perf_counter_ns()
        if not self.win or self.planning is not None or not self.pools.valid(now):return
        if self.bench and self.app._timed_mix_owned:return
        ps=self.pools.stable()
        if len(ps)!=8:return
        visible={i for i in POOLS if ps[i]==PRESENT}
        token=self.planning=object();q=Queue();domain=self.pools.rows[-1][1]
        letter,bench=self.letter,self.bench
        if bench:self.bench_candidate=None
        cancelled=self.cancel_build=Event()
        self.ui_values.pop('plan_live',None)
        first,last=self.pools.rows[0],self.pools.rows[-1]
        self.plan=None;self.playing=False;self.canvas.delete('all');self.slider.config(state='disabled')
        self.play_btn.config(state='disabled',text='播放模拟')
        self.info.set('正在用确认有样品且出口可用的池规划，不发送电极命令。')
        def work():
            try:q.put((isolated_plan(visible,cancelled,letter),''))
            except Exception as exc:q.put((None,str(exc)))
        Thread(target=work,daemon=True).start()
        candidate=[]
        def poll():
            self.build_timer=None
            if self.planning is not token or self.win is None:return
            if bench and (self.app._timed_mix_owned or self.app.auto_running or self.app._experiment_active
                    or self.app.hardware_auto_owned or self.app.bench_letter_var.get()!=letter
                    or self.app.open_loop_kind_var.get()!=BENCH_KINDS[letter]):
                self.planning=None;cancelled.set();self.info.set('任务或字形已更换，未载入路线');return
            if not candidate:
                try:plan,err=q.get_nowait()
                except Empty:self.build_timer=self.app.root.after(60,poll);return
                if not plan:self.planning=None;self.info.set(err);return
                candidate.extend((plan,time.monotonic()+5))
            plan,deadline=candidate
            current=self.pools.stable() if self.pools.valid(time.perf_counter_ns()) else {}
            if ((self.pools.rows and self.pools.rows[-1][1]!=domain)
                    or any(ps[i]!=v for i,v in current.items()) or time.monotonic()>deadline):
                self.planning=None;self.info.set('规划后未能重新确认相同供液池，请待画面稳定后重试');return
            if current!=ps or self.pools.rows[-1][2]<=last[2]:
                self.info.set(f'{letter} 路线已计算，正在用新帧复核供液池')
                self.build_timer=self.app.root.after(50,poll);return
            self.planning=None
            evidence=dict(kind='live_preview',rule_version=RULE_VERSION,domain=domain,first_sdk_frame=first[2],last_sdk_frame=last[2],
                          received_ns=[first[3],last[3]],pool_states=ps)
            try:folder=export_preview(plan,Path(self.app.open_loop_output_root).parent/(
                'bench_letter_plans' if bench else 'cse_visual_plans'),evidence,letter,bench)
            except OSError as exc:self.info.set(f'保存失败：{exc}');return
            self.plan=plan;self.plan_domain=domain;self.plan_pools=dict(ps);self.k=0;self.selected_ns=time.perf_counter_ns()
            self.slider.config(to=plan.length-1,state='normal');self.slider.set(0)
            self.summary=(('待执行实物路线：' if bench else '模拟：')+f'{len(plan.routes)} 滴，{plan.length-1} 步；各池需求（非实测余量）：'
                          +str(dict(sorted(Counter(v[0] for v in plan.pulls.values()).items())))+f'。结果：{folder}')
            self.info.set(self.summary)
            if bench:
                self.bench_candidate=(letter,plan,dict(evidence,planning_folder=str(folder)))
                self.bench_display_plan=self.app._open_loop_plan=plan.bind_initial(())
                self.app._open_loop_preview=True
                self.app._draw_matrix_canvas()
                self.app.open_loop_status_var.set(f'{letter} 实物路线已就绪：{len(plan.routes)} 滴，{plan.length-1} 步；尚未输出')
            self.play_btn.config(state='normal');self.draw()
        poll()

    def select(self,value):
        if self.plan is not None and self.k!=int(value):
            self.k=int(value);self.selected_ns=time.perf_counter_ns();self.draw()

    def draw(self):
        c=self.canvas;c.delete('all')
        for n in range(21):
            p=43+22*n
            c.create_line(p,43,p,483,fill='#c7cdd2');c.create_line(43,p,483,p,fill='#c7cdd2')
        def xy(i):
            r,col=cell(i);return 54+22*col,54+22*r
        for i in reminder_ids():
            if i<=400:
                x,y=xy(i);c.create_rectangle(x-10,y-10,x+10,y+10,fill='#d9dce0',outline='')
        for pool,throat in THROATS.items():
            x,y=xy(throat);x=max(24,min(504,x));y=max(24,min(504,y))
            c.create_text(x,y,text=str(pool),fill='#226c58' if self.plan_pools[pool]==PRESENT else '#8c9395')
        for i in self.plan.positions_at(self.plan.length-1).values():
            x,y=xy(i);c.create_rectangle(x-10,y-10,x+10,y+10,outline='#77904d',fill='#e4efcf')
        colors=dict(zip(sorted(THROATS),('#3269ab','#ab4351','#7651a1','#a06424','#267e70','#57682b')))
        following=self.plan.positions_at(min(self.k+1,self.plan.length-1))
        for d,i in self.plan.positions_at(self.k).items():
            x,y=xy(i);color=colors[self.plan.pulls[d][0]]
            nxt=following.get(d,i)
            if nxt!=i:c.create_line(x,y,*xy(nxt),arrow='last',fill=color,width=2)
            c.create_oval(x-7,y-7,x+7,y+7,fill=color,outline='')
        c.scale('all',0,0,self.size/528,self.size/528)

    def play(self):
        if not self.plan:return
        if self.play_timer is not None:self.app.root.after_cancel(self.play_timer);self.play_timer=None
        self.playing=not self.playing
        token=self.playing_token=object()
        self.play_btn.config(text='暂停模拟' if self.playing else '播放模拟')
        if self.playing and self.k==self.plan.length-1:self.slider.set(0);self.select(0)
        def advance():
            self.play_timer=None
            if not self.win or not self.playing or self.playing_token is not token:return
            if self.k+1>=self.plan.length:
                self.playing=False;self.play_btn.config(text='播放模拟');return
            k=self.k+1;self.slider.set(k);self.select(k);self.play_timer=self.app.root.after(800,advance)
        if self.playing:self.play_timer=self.app.root.after(800,advance)
