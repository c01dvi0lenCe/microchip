"""Observation-only multi-region UI; automatic task context is strictly read-only."""
import json
import time
import tkinter as tk
from tkinter import filedialog,ttk

from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.task_regions import TaskRegion, contains_roi
from .vision_task_context import load_observation_setup,regions_from_open_loop


def _journal_return(detector, packet, **row):
    detector.log.append('returns',row)
    segment=getattr(detector,'recording_segment',None)
    if segment is not None:segment.append(packet,'returns',row)


class DualVisionDisplayMixin:
    def _init_dual_vision(self):
        self.vision_mode_var=tk.StringVar(value='单任务')
        self._watch_domain=None
        self.vision_region_var=tk.StringVar(value='自动')
        self._vision_pixel_regions=[];self._vision_binding=None;self._vision_follow_open_loop=False
        self._vision_margin_px=64;self._vision_selection_role='inspection';self._vision_watch_number=0
        self._vision_region_results={};self._vision_region_rates={};self._vision_region_previous={}
        self._vision_last_regions=None;self._vision_context_signature=None;self._vision_context_epoch=0
        self._vision_binding_error=''

    def _build_dual_vision_controls(self,parent):
        row=tk.Frame(parent,bg=self.colors['panel']);row.pack(fill='x',padx=8,pady=2)
        self.vision_mode_combo=ttk.Combobox(row,textvariable=self.vision_mode_var,
            values=('单任务','双层优先','完整同帧'),state='readonly',width=9)
        self.vision_mode_combo.pack(side='left')
        self.vision_mode_combo.bind('<<ComboboxSelected>>',lambda _:self._update_vision_region_choices())
        for title,command in [('添加观察区',self._select_vision_watch),('清空观察区',self._clear_vision_watches),
                              ('区域配置',self._load_vision_setup)]:
            tk.Button(row,text=title,command=command).pack(side='left',padx=2)
        self.vision_region_combo=ttk.Combobox(row,textvariable=self.vision_region_var,
            values=('自动','巡检'),state='readonly',width=10)
        self.vision_region_combo.pack(side='left',padx=2)
        self.vision_region_combo.bind('<<ComboboxSelected>>',lambda _:self._vision_select_result())

    def _select_vision_watch(self):
        if self.camera_recording or self._recording_vision:
            self.vision_status_var.set('本段录像结束后可重选区域');return
        if self.vision_mode_var.get()=='储液池跟随':
            self._choose_reservoir();return
        self._select_vision_roi()
        if self._vision_selecting:
            self._vision_selection_role='watch'
            self.vision_status_var.set('拖框包含源、目标及完整移动范围；芯片挪动后请重新框选')

    def _clear_vision_watches(self):
        if self._vision_detector is not None:
            self.vision_status_var.set('请先停止检测再修改观察区');return
        self._vision_pixel_regions=[];self.vision_region_var.set('自动');self._update_vision_region_choices()
        self.vision_status_var.set('像素观察区已清空 · 可继续整芯片巡检')

    def _load_vision_setup(self):
        if self._vision_detector is not None:
            self.vision_status_var.set('请先停止检测再加载区域配置');return
        packet=self._latest_camera_packet
        if packet is None:self.vision_status_var.set('请先开启预览，按当前采集域校验区域配置');return
        path=filedialog.askopenfilename(parent=self.root,title='加载检测区域配置',filetypes=[('JSON','*.json')])
        if not path:return
        try:setup=load_observation_setup(path,packet)
        except Exception as exc:self.vision_status_var.set('区域配置拒绝：'+str(exc));return
        self._vision_pixel_regions=list(setup['regions']);self._vision_binding=setup['binding']
        self._watch_domain=self._packet_domain(packet)
        self._vision_follow_open_loop=setup['follow_open_loop'];self._vision_margin_px=setup['margin_px']
        self._vision_context_signature=None;self._vision_binding_error='';self._update_vision_region_choices()
        self.vision_status_var.set('区域配置已载入 · '+('合格配准仅用于观察区域' if self._vision_binding else '像素观察区未配准'))

    def _current_observation_regions(self):
        packet=self._latest_camera_packet
        regions=list(self._vision_pixel_regions)
        for region in regions:region.validate_packet(packet)
        self._vision_binding_error=''
        if self._vision_binding is not None and self._vision_follow_open_loop:
            plan=self._open_loop_plan
            sequence=getattr(self,'_timed_mix',None)
            if getattr(sequence,'plan',None) is not plan:sequence=None
            signature=(id(plan),getattr(sequence,'index',None),getattr(sequence,'pending',None) is not None,
                       packet.video_id,packet.image_bgr.shape)
            if signature!=self._vision_context_signature:
                self._vision_context_epoch+=1;self._vision_context_signature=signature
            try:regions.extend(regions_from_open_loop(plan,sequence,self._vision_binding,packet,
                epoch=self._vision_context_epoch,margin_px=self._vision_margin_px))
            except ValueError as exc:self._vision_binding_error='自动电极区域已拒绝：'+str(exc)
        if len(regions)>PriorityVisionDetector.MAX_REGIONS:raise ValueError('活动观察区超过本版8区容量')
        if self.vision_mode_var.get() in ('单任务','多滴同帧','储液池跟随'):
            chip=self._vision_roi
            if self._watch_domain is not None and self._watch_domain!=self._packet_domain(packet):
                raise ValueError('相机或裁剪范围已变化，请重新选择检测区域')
            if self._vision_chip_domain is not None and self._vision_chip_domain!=(packet.video_id,packet.image_bgr.shape):
                raise ValueError('采集域已改变，请重新定位芯片')
            h,w=packet.image_bgr.shape[:2]
            if self.vision_mode_var.get()=='多滴同帧':
                if len(regions)<2:raise ValueError('请分别框选至少两滴的观察区')
                for i,r in enumerate(regions):
                    x,y,rw,rh=r.roi
                    if rw>384 or rh>384:raise ValueError('多滴观察每个框限原图 384×384 像素')
                    for prev in regions[:i]:
                        a,b,c,d=prev.roi
                        if min(x+rw,a+c)>max(x,a) and min(y+rh,b+d)>max(y,b):
                            raise ValueError('多滴观察框不能重叠，请在设置中重置多滴观察区')
            elif self.vision_mode_var.get()=='储液池跟随':
                allowed=({self._mix_window.region.region_id} if self._mix_window is not None else set(self._outlet_seeds))
                if not regions or allowed!={r.region_id for r in regions}:
                    raise ValueError('请先点击按储液池，指定本次加样出口')
            elif len(regions)!=1:raise ValueError('请先选择一个检测区域')
            if chip and not contains_roi((0,0,w,h),chip):raise ValueError('芯片范围不在当前原图内，请重新定位')
            if chip and any(not contains_roi(chip,r.roi) for r in regions):raise ValueError('观察区须完整位于芯片范围内')
        return tuple(regions)

    @staticmethod
    def _packet_domain(p):
        return (p.video_id,p.image_bgr.shape,getattr(p.timing,'sensor_offset_x',None),
                getattr(p.timing,'sensor_offset_y',None))

    def _refresh_dual_regions(self):
        detector=self._vision_detector
        if not isinstance(detector,PriorityVisionDetector) or self._latest_camera_packet is None:return
        try:regions=self._current_observation_regions()
        except ValueError as exc:self._vision_binding_error=str(exc);regions=()
        if regions!=self._vision_last_regions:
            previous={r.region_id:r for r in (self._vision_last_regions or ())}
            detector.update_regions(regions);self._vision_last_regions=regions
            if detector.same_frame_groups:
                self._same_frame_results=();self._watch_run=None;self._window_ready=False
            allowed={r.region_id for r in regions}|{'__inspection__'}
            current={r.region_id:r for r in regions}
            self._vision_region_results={k:v for k,v in self._vision_region_results.items()
                if k in allowed and k!='__inspection__' and previous.get(k)==current.get(k)}
            self._update_vision_region_choices()
            # A task epoch/binding change invalidates both the selected result and
            # any already rendered overlay until the new region completes.
            self._vision_select_result(render=False)
            if self.vision_view_var.get()!='原图' and self._vision_latest_result is None:
                if self.vision_mode_var.get()!='储液池跟随':self.vision_view_var.set('原图')
                if self.latest_camera_frame_bgr is not None:
                    self._show_camera_bgr(self.latest_camera_frame_bgr)

    def _update_vision_region_choices(self):
        if hasattr(self,'vision_region_combo'):
            ids=[r.region_id for r in (self._vision_last_regions or self._vision_pixel_regions)]
            single=self.vision_mode_var.get()=='单任务'
            choices=('自动',*ids) if single else ('自动','巡检',*ids)
            self.vision_region_combo.config(values=choices)
            if self.vision_region_var.get() not in choices:self.vision_region_var.set('自动')

    def _accept_region_result(self,result):
        detector=self._vision_detector
        if self.vision_mode_var.get()=='单任务' and detector is not None:
            p=result.packet
            now=time.perf_counter_ns()
            ns=getattr(p.timing,'receive_perf_counter_ns',None)
            age=None if ns is None else (now-ns)/1e6
            fresh=bool(result.data_valid and result.mask is not None and age is not None and 0<=age<=250)
            epoch,sdk=p.capture_key
            prev=getattr(self,'_watch_run',None)
            if fresh:
                extends=prev and epoch==prev[0] and sdk==prev[1]+1 and 0<ns-prev[2]<=180_000_000
                self._watch_run=(epoch,sdk,ns,prev[3] if extends else ns,prev[4]+1 if extends else 1)
            else:self._watch_run=None
            run=self._watch_run
            self._window_ready=bool(run and run[4]>=5 and ns-run[3]>=250_000_000)
            _journal_return(detector,p,region_id=result.region_id,capture_epoch=epoch,sdk_frame_number=sdk,
                host_receive_perf_counter_ns=ns,return_perf_ns=now,return_age_ms=age,fresh=fresh,window_ready=self._window_ready)
        previous=self._vision_region_previous.get(result.region_id)
        valid=result.data_valid
        rate=0.
        if valid and previous is not None and previous[0]!=(result.packet.video_id,result.packet.capture_key):
            rate=1e9/max(1,result.completed_perf_ns-previous[1])
        self._vision_region_rates[result.region_id]=rate
        if valid:self._vision_region_previous[result.region_id]=((result.packet.video_id,result.packet.capture_key),result.completed_perf_ns)
        self._vision_region_results[result.region_id]=result
        self._vision_select_result(render=False)

    def _accept_same_frame_group(self,group,detector):
        # The batch is one immutable camera packet, not the last result of each watch.
        packet=group[0].packet
        outlet=bool(getattr(self,'_outlet_tracks',None)) and self.vision_mode_var.get()=='储液池跟随'
        wrong_epoch=outlet and {(r.region_id,r.roi,r.epoch) for r in group}!={
                (r.region_id,r.roi,r.epoch) for r in self._vision_last_regions}
        current=getattr(self,'_latest_camera_packet',None)
        wrong_source=outlet and (current is None or packet.capture_key[0]!=current.capture_key[0]
            or self._packet_domain(packet)!=self._packet_domain(current))
        if wrong_source or wrong_epoch or not all(r.packet is packet for r in group) or {r.region_id for r in group}!={
                r.region_id for r in self._vision_last_regions}:
            self._same_frame_results=();self._vision_latest_result=None;self._watch_run=None;self._window_ready=False
            self.vision_status_var.set('多滴只读｜观察区或帧不同步');return
        now=time.perf_counter_ns();ns=getattr(packet.timing,'receive_perf_counter_ns',None)
        age=None if ns is None else (now-ns)/1e6
        self._same_frame_return_ms=age
        fresh=age is not None and 0<=age<=250 and all(r.data_valid and r.mask is not None for r in group)
        epoch,sdk=packet.capture_key;prev=self._watch_run
        if fresh:
            extends=prev and epoch==prev[0] and sdk==prev[1]+1 and 0<ns-prev[2]<=180_000_000
            self._watch_run=(epoch,sdk,ns,prev[3] if extends else ns,prev[4]+1 if extends else 1)
        else:self._watch_run=None
        run=self._watch_run
        self._window_ready=bool(run and run[4]>=5 and ns-run[3]>=250_000_000)
        for r in group:
            _journal_return(detector,packet,region_id=r.region_id,capture_epoch=epoch,sdk_frame_number=sdk,
                host_receive_perf_counter_ns=ns,return_perf_ns=now,return_age_ms=age,fresh=fresh,window_ready=self._window_ready)
        self._same_frame_results=group
        self._vision_latest_result=group[0] if fresh else None
        if outlet:
            self._follow_outlets(group,fresh,detector)
        if not fresh:
            prefix=self._outlet_status() if outlet else '多滴只读'
            self.vision_status_var.set(prefix+'｜整组延迟或不完整｜连续证据不足')
        if self.vision_view_var.get()=='叠加' and time.monotonic()>=getattr(self,'_next_overlay',0):
            self._vision_view_changed();self._next_overlay=time.monotonic()+.1

    def _vision_select_result(self,render=True):
        choice=self.vision_region_var.get();cache=self._vision_region_results
        if choice=='巡检':result=cache.get('__inspection__')
        elif choice=='自动':result=next((r for key,r in cache.items() if key!='__inspection__'),cache.get('__inspection__'))
        else:result=cache.get(choice)
        packet=self._latest_camera_packet
        if result is not None and packet is not None and (result.packet.video_id!=packet.video_id
                or result.packet.image_bgr.shape!=packet.image_bgr.shape):result=None
        self._vision_latest_result=result
        if render and self.vision_view_var.get()!='原图':self._vision_view_changed()

    def _dual_status(self,result,detector):
        if self.vision_mode_var.get()=='单任务':
            prefix='录像中' if self.camera_recording else '只读检测'
            if not self._fresh_overlay(result):
                if result.mask is not None and result.tile_count>1:
                    return prefix+'｜检测延迟，请缩小到源、目标电极看实时轮廓'
                return prefix+'｜检测延迟'
            return prefix+('｜检测及时' if self._window_ready else '｜连续证据不足')
        age=result.source_age_ms/1000+(time.perf_counter_ns()-result.completed_perf_ns)/1e9
        limit=detector.max_inspection_age_s if result.kind=='rolling_inspection' else detector.max_task_age_s
        state='数据新鲜' if result.data_valid and age<=limit else '数据无效/过期'
        label='巡检分区' if result.kind=='rolling_inspection' else result.region_id
        rate=self._vision_region_rates.get(result.region_id,0.)
        self._vision_fps=rate
        return (f'{result.backend} · 接收 {detector.receive_fps:.1f}fps · {label} 有效新帧 {rate:.2f}fps · '
            f'{result.processing_ms:.0f}ms · 年龄 {age:.2f}s · 源帧 {result.packet.capture_identity} · {state} · '
            f'{len(result.components)}个候选 · '+('未配准' if result.kind=='pixel_observation' else '身份未核验')+
            (' · 需要重新定位' if result.needs_relocalization else '')+
            (' · '+result.error if result.error else '')+
            (' · '+self._vision_binding_error if self._vision_binding_error else ''))
