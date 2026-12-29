"""Operator sensing display only. Never updates task/control perception fields."""
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import filedialog,ttk
import uuid

import cv2
from dmf.vision.config import load_yaml
from dmf.vision.g4_model import G4UNetPredictor
from dmf.vision.image_io import write_image
from dmf.vision.whole_chip import WholeChipDetector
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.task_regions import TaskRegion
from .dual_vision_display import DualVisionDisplayMixin
from .recording_vision import RecordingVisionMixin
from .reservoir_vision import ReservoirVisionMixin
from .status_display import StatusDisplay


class RealtimeVisionControllerMixin(RecordingVisionMixin,DualVisionDisplayMixin,ReservoirVisionMixin):
    def _init_realtime_vision(self):
        repo=Path(__file__).resolve().parents[1]
        # This G4 package failed the 120-ROI batch audit. Preserve the audited
        # single-image setting across application restarts, not just one worker.
        defaults=dict(model_package='models/g4_unet',device='auto',batch_size=1,output_root='results/realtime_vision',
            native_single=False,task_period_s=.1,max_task_age_s=.25,max_inspection_age_s=1.,inspection_period_s=1.)
        self._vision_settings=dict(defaults)
        self._vision_config_error=''
        try:
            for name in ('realtime_vision.yaml','realtime_vision.local.yaml'):
                p=repo/'configs'/name
                if p.exists():self._vision_settings.update(load_yaml(p))
            if any(not isinstance(self._vision_settings[k],str) or not self._vision_settings[k]
                   for k in ('model_package','output_root')):raise ValueError('model_package/output_root须为非空路径')
            if self._vision_settings['device'] not in ('auto','cpu','cuda'):raise ValueError('device须为auto/cpu/cuda')
            if type(self._vision_settings['batch_size']) is not int or self._vision_settings['batch_size'] not in (1,4):
                raise ValueError('batch_size须为1或4')
            if type(self._vision_settings['native_single']) is not bool:raise ValueError('native_single须为布尔值')
            for key in ('task_period_s','max_task_age_s','max_inspection_age_s','inspection_period_s'):
                value=self._vision_settings[key]
                if type(value) not in (int,float) or value<0 or (key!='inspection_period_s' and value==0):
                    raise ValueError(f'{key}须为有效非负秒数')
                if value>60:raise ValueError(f'{key}不能超过60秒')
        except Exception as exc:
            self._vision_config_error=str(exc);self._vision_settings=dict(defaults)
        model=Path(self._vision_settings['model_package'])
        self.vision_package_var=tk.StringVar(value=str(model if model.is_absolute() else repo/model))
        self.vision_view_var=tk.StringVar(value='原图')
        self.vision_status_var=tk.StringVar(value='仅检测 · 未启动 · 未配准')
        output=Path(self._vision_settings['output_root'])
        self._vision_output_root=output if output.is_absolute() else repo/output
        self._vision_detector=None;self._vision_latest_result=None;self._vision_poll_id=None
        self._vision_submit_failure=None
        self._vision_accepting=False;self._vision_roi=None;self._vision_selecting=False
        self._vision_chip_domain=None
        self._vision_select_start=None;self._vision_display_frame_id=None
        self._vision_drag_end=None;self._outlet_pick=None;self._outlet_seeds={};self._outlet_tracks={}
        self._mix_pair=();self._mix_window=None;self._mix_target=None
        self._latest_camera_packet=None;self._vision_snapshot_worker=None;self._vision_snapshot_error=''
        self._vision_snapshot_path=None;self._vision_previous_end=None;self._vision_fps=0.
        self._hardware_preview_overwrites=0
        self._init_dual_vision()
        self._init_recording_vision()

    def _build_realtime_vision_controls(self,parent):
        row=tk.Frame(parent,bg=self.colors['panel']);row.pack(fill='x',padx=8,pady=2)
        self.btn_readonly_detection=tk.Button(row,text='开启检测',command=self._toggle_readonly_detection)
        self.btn_readonly_detection.pack(side='left',padx=2)
        self.btn_last_experiment=tk.Button(row,text='打开本次实验',command=self._open_last_recording,state='disabled')
        self.btn_last_experiment.pack(side='left',padx=2)
        tk.Button(row,text='设置',command=self._vision_settings_dialog).pack(side='right')
        StatusDisplay(parent,self.vision_status_var,bg=self.colors['panel'],
                      fg=self.colors['muted']).pack(fill='x',padx=8,pady=(0,3))
        if self._vision_config_error:self.vision_status_var.set('视觉配置错误：'+self._vision_config_error)

    def _toggle_readonly_detection(self):
        if self._recording_vision is not None:
            self.vision_status_var.set('本段联动录像期间保持检测；结束本段后可切换');return
        if self._vision_detector is not None:
            if self._vision_accepting:self.stop_realtime_detection()
            return
        if not self.camera_running or self._latest_camera_packet is None:
            self.vision_status_var.set('请先开启预览，等相机显示画面后再开启检测');return
        if self._experiment_active or getattr(self,'_finder',None):
            self.vision_status_var.set('相机正在执行其他视觉任务，暂不能开启检测');return
        desk=getattr(self,'layout_desk',None)
        if desk and (desk.visible or desk.detecting):
            desk.toggle_detection();return
        self._start_auto_preview_detection()

    def _sync_readonly_button(self):
        button=getattr(self,'btn_readonly_detection',None)
        if button is not None:
            stopping=self._vision_detector is not None and not self._vision_accepting
            desk=getattr(self,'layout_desk',None)
            button.config(text='正在停止检测' if stopping else '停止检测' if self._vision_accepting or (desk and desk.detecting) else '开启检测',
                          state='disabled' if stopping else 'normal')

    def _toggle_continuous_detection(self):
        if self._recording_vision or self.camera_recording:return
        if getattr(self,'_finder',None):
            self.vision_status_var.set('正在查找芯片快照候选，请稍候');return
        if self._vision_detector is not None:
            self.stop_realtime_detection()
            return
        if self.vision_mode_var.get() not in ('单任务','多滴同帧','储液池跟随'):
            self.vision_status_var.set('持续检测仅使用局部观察区，请先定位液滴');return
        self._continuous_detection=True
        if not self.start_realtime_detection():self._continuous_detection=False

    def _start_auto_preview_detection(self):
        if not self._operator_only or self._experiment_active or not self.camera_running or self._vision_detector:return
        self._shadow_setup=None
        self._contact_setup=None
        from dmf.vision.auto_detector import AutoMoveDetector
        from dmf.vision.native_inference import NativeTileG4Predictor
        package=Path(self.vision_package_var.get());device=self._vision_settings['device']
        if self._vision_config_error or not package.is_dir():
            self.vision_status_var.set('液滴检测不可用，仍可录像：'+(self._vision_config_error or '未找到模型包'));return
        try:
            detector=AutoMoveDetector(lambda:NativeTileG4Predictor(package,device=device),
                self._vision_output_root/('auto_'+uuid.uuid4().hex),save_masks=False)
        except Exception as exc:
            self.vision_status_var.set(f'检测未启动，仍可录像：{exc}');return
        self._vision_detector=detector;self._vision_accepting=self._continuous_detection=True
        self._sync_readonly_button()
        self.vision_view_var.set('叠加');self._vision_latest_result=None
        detector.submit(self._latest_camera_packet)
        self._poll_realtime_vision()

    def _poll_auto_preview(self,detector):
        from .dual_vision_display import _journal_return
        status=detector.auto_status
        contact=getattr(detector,'contact_trial',None)
        trial_status=contact.status if contact else ''
        view=detector.poll_view()
        if view and self._vision_accepting:
            self._auto_partial_displayed=False
            group,states=view;p=group[0].packet;now=time.perf_counter_ns()
            ns=p.timing.receive_perf_counter_ns
            age=None if ns is None else (now-ns)/1e6
            fresh=detector.footprint is not None and all(self._fresh_overlay(r) for r in group)
            if getattr(self,'_recording_vision',None) and 'shadow' in self._recording_vision:
                from .shadow_trial import observe_trial
                trial_status=observe_trial(self,detector,group,states,fresh)
            for r in group:
                _journal_return(detector,p,region_id=r.region_id,capture_epoch=p.capture_key[0],
                    sdk_frame_number=p.capture_identity,host_receive_perf_counter_ns=ns,return_perf_ns=now,
                    return_age_ms=age,fresh=fresh,window_ready=False)
            self._vision_latest_result=group[0] if fresh else None
            if fresh:
                count=sum(s=='following' for s in states.values())
                unknown=sum(s in ('unassociated','reconfirm') for s in states.values())
                status=f'局部跟踪 {count} 滴'
                if unknown:
                    status=(status+f'｜另见 {unknown} 个待复核轮廓' if count
                            else f'本帧可见 {unknown} 个轮廓｜身份待复核')
                if len(states)>count+unknown:status+='｜部分液滴待复核'
                if not group[0].scene_complete:status+=f'｜本组 {len(group)} / 场内 {group[0].scene_count}，非全片同帧'
                active=sum(r.motion_priority for r in group)
                if active:status+=f'｜移动优先 {active}'
                self._auto_display_status=status
            if fresh and time.monotonic()>=getattr(self,'_next_overlay',0):
                self._auto_view_states=states
                self._show_camera_bgr(p.image_bgr,observation=group);self._next_overlay=time.monotonic()+.08
            if not fresh:status='整组结果不同步或已延迟'
        elif self._vision_latest_result is not None and not self._fresh_overlay(self._vision_latest_result):
            self._vision_latest_result=None;status+='｜等待新帧'
        elif not view and self._vision_latest_result is None and status.startswith('局部跟踪'):
            status='等待新鲜观测'
        elif not view and self._vision_latest_result is not None and status.startswith('局部跟踪'):
            status=getattr(self,'_auto_display_status',status)
        if (self._vision_accepting and (self._vision_latest_result is None or
                getattr(self,'_auto_partial_displayed',False)) and
                time.monotonic()>=getattr(self,'_next_partial_preview',0)):
            partial=detector.poll_partial_preview()
            if partial and all(self._fresh_overlay(r) for r in partial):
                p=partial[0].packet
                self._auto_view_states={r.region_id:'reconfirm' for r in partial}
                status=f'本帧已见 {len(partial)} 个轮廓｜整组复核中'
                self._vision_latest_result=partial[0];self._auto_partial_displayed=True;self._auto_display_status=status
                self._show_camera_bgr(p.image_bgr,observation=partial)
                self._next_partial_preview=time.monotonic()+.08
                detector.note_partial_preview(partial)
        if detector.capacity_block and '容量' not in status:status+='｜候选超出容量，未覆盖全片'
        session=getattr(self,'_recording_vision',None)
        if session and 'shadow' in session:
            status+='｜'+(trial_status or session['shadow'].status)
        elif contact:status+='｜'+contact.status
        self.vision_status_var.set('只读检测｜'+status)

    def _vision_settings_dialog(self):
        from .camera_settings_dialog import show_settings
        if self._recording_vision or self.camera_recording:
            self.vision_status_var.set('请在本段录像结束后修改设置');return
        show_settings(self)

    def start_realtime_detection(self,save_masks=False):
        if not self._operator_only or self._experiment_active or self._vision_detector is not None:return False
        session=getattr(self,'_recording_vision',None)
        if session is not None and session['data']['status']=='recording':
            self.vision_status_var.set('本段检测已停止，请结束录像后再重新启动');return False
        if not self.camera_running or self._latest_camera_packet is None:
            self.vision_status_var.set('请先开启相机预览并等待真实画面');return False
        if self._vision_config_error:
            self.vision_status_var.set('视觉配置错误：'+self._vision_config_error);return False
        package=Path(self.vision_package_var.get()).expanduser()
        if not package.is_dir():
            self.vision_status_var.set('模型包不存在，请复制模型包或重新选择');return False
        output=(session['video'].with_suffix('.detection') if session else
                self._vision_output_root/(datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:8]))
        try:
            device=self._vision_settings['device'];batch=self._vision_settings['batch_size']
            factory=lambda:G4UNetPredictor(package,device=device,batch_size=batch)
            single=self.vision_mode_var.get()=='单任务'
            outlet=self.vision_mode_var.get()=='储液池跟随'
            group=outlet or self.vision_mode_var.get()=='多滴同帧'
            if single or group or self.vision_mode_var.get()=='双层优先':
                from dmf.vision.task_regions import SINGLE_TASK_PERIOD_S
                if single or group or self._vision_settings.get('native_single',False):
                    from dmf.vision.native_inference import NativeTileG4Predictor
                    factory=lambda:NativeTileG4Predictor(package,device=device,batch_size=1)
                if outlet:self._arm_outlet_tracks()
                regions=self._current_observation_regions()
                self._vision_last_regions=regions;self._vision_region_results.clear()
                self._vision_region_rates.clear();self._vision_region_previous.clear()
                self._vision_detector=PriorityVisionDetector(factory,output,regions,self._vision_roi,
                    task_period_s=SINGLE_TASK_PERIOD_S if single or group else self._vision_settings.get('task_period_s',.1),
                    inspection_enabled=not (single or group),same_frame_groups=group,
                    save_masks=not getattr(self,'_continuous_detection',False),
                    max_task_age_s=.25 if single or group else self._vision_settings.get('max_task_age_s',.25),
                    max_inspection_age_s=self._vision_settings.get('max_inspection_age_s',1.),
                    inspection_period_s=self._vision_settings.get('inspection_period_s',1.),clock_policy='live')
                self._update_vision_region_choices()
            else:self._vision_detector=WholeChipDetector(factory,output,self._vision_roi,save_masks=save_masks)
        except Exception as exc:
            self.vision_status_var.set(f'检测未启动：{exc}');return False
        self._vision_selecting=False;self._vision_select_start=None
        self._vision_accepting=True;self._vision_latest_result=None
        self._sync_readonly_button()
        self._watch_run=None;self._window_ready=False;self._same_frame_results=()
        self._vision_previous_end=None;self._vision_fps=0.
        if hasattr(self,'vision_mode_combo'):self.vision_mode_combo.config(state='disabled')
        self.vision_status_var.set('正在后台加载模型 · 仅检测，不控制电极')
        self._vision_detector.submit(self._latest_camera_packet)
        self._poll_realtime_vision();return True

    def _submit_realtime_packet(self,packet):
        # Called from camera worker; no Tk access or serial/control references.
        detector=self._vision_detector
        if detector is not None and self._vision_accepting:
            try:
                domain=getattr(self,'_watch_domain',None)
                if domain is None or domain==self._packet_domain(packet):detector.submit(packet)
                else:raise ValueError('采集域变化，需重新选区')
            except Exception as exc:
                # A sensing failure is not a camera failure. Tk handles the message.
                self._vision_submit_failure=(detector,str(exc))
                self._vision_accepting=False

    def _poll_realtime_vision(self):
        if self._vision_poll_id is not None:
            self.root.after_cancel(self._vision_poll_id);self._vision_poll_id=None
        detector=self._vision_detector
        if detector is not None:
            fault=self._vision_submit_failure
            if fault and fault[0] is detector:
                self._vision_submit_failure=None;self._vision_latest_result=None
                if self._recording_vision:
                    self._recording_vision['data']['errors'].append('detection_input_failed: '+fault[1])
                    self._write_recording_vision(self._recording_vision)
                detector.stop()
                self.vision_status_var.set('检测异常，原片继续录制：'+fault[1] if self.camera_recording else fault[1])
            if getattr(detector,'auto_move',False) is True and detector.worker.is_alive():
                self._poll_auto_preview(detector)
                self._vision_poll_id=self.root.after(12,self._poll_realtime_vision)
                return
            self._refresh_dual_regions()
            grouped=getattr(detector,'same_frame_groups',False) is True
            if grouped:
                group=detector.poll_group()
                if group and self._vision_accepting:self._accept_same_frame_group(group,detector)
            for _ in range(0 if grouped else PriorityVisionDetector.MAX_REGIONS+1):
                result=detector.poll_result()
                if result is None:break
                if self._vision_accepting and hasattr(result,'region_id'):
                    self._accept_region_result(result)
                    if self.vision_view_var.get()!='原图' and time.monotonic()>=getattr(self,'_next_overlay',0):
                        self._vision_view_changed();self._next_overlay=time.monotonic()+.1
                    continue
                if not self._vision_accepting:continue
                if result.error:
                    self._vision_latest_result=None
                    self.vision_status_var.set('本帧检测失败：'+result.error)
                else:
                    if self._vision_previous_end is not None:
                        self._vision_fps=1e9/max(1,result.completed_perf_ns-self._vision_previous_end)
                    else:self._vision_fps=1000/max(.001,result.processing_ms)
                    self._vision_previous_end=result.completed_perf_ns
                    self._vision_latest_result=result
                    if self.vision_view_var.get()!='原图':self._vision_view_changed()
            result=self._vision_latest_result
            if result is not None and self._vision_accepting:
                if grouped:
                    visible=self._fresh_overlay(result)
                    outlet=self.vision_mode_var.get()=='储液池跟随'
                    title=self._outlet_status() if outlet else '多滴只读'
                    self.vision_status_var.set(f'{title}｜{len(self._same_frame_results)} 区同帧 · {self._same_frame_return_ms:.0f} ms｜'+
                        ('结果及时' if visible else '已延迟')+
                        ('｜只观察，不判到达' if outlet else
                         '｜连续时间窗满足' if visible and self._window_ready else '｜连续证据不足'))
                elif hasattr(result,'region_id'):self.vision_status_var.set(self._dual_status(result,detector))
                else:
                    age=(time.perf_counter_ns()-result.submitted_perf_ns)/1e9
                    self.vision_status_var.set(f'{result.backend} · 接收 {detector.receive_fps:.1f}fps · 整帧检测 {self._vision_fps:.2f}fps · '
                    f'{result.processing_ms:.0f}ms · 输入年龄 {age:.1f}s · 源帧 {result.packet.capture_identity} · '
                    f'{len(result.components)}个候选 · 未配准'+
                    (f' · 诊断 {result.quality_diagnostic}' if result.quality_diagnostic else ''))
                if (self.vision_view_var.get()=='叠加' and self._vision_display_frame_id is not None
                        and not self._fresh_overlay(result) and self.latest_camera_frame_bgr is not None):
                    self._vision_display_frame_id=None;self._show_camera_bgr(self.latest_camera_frame_bgr)
            if detector.error:
                self._vision_latest_result=None
                self.vision_status_var.set(('录像中｜检测异常：' if self.camera_recording else '检测失败：')+detector.error)
            if not detector.worker.is_alive():
                self._vision_detector=None;self._vision_accepting=False
                self._sync_readonly_button()
                self._continuous_detection=False
                if hasattr(self,'btn_link'):self.btn_link.config(text='开始检测')
                if hasattr(self,'vision_mode_combo'):self.vision_mode_combo.config(state='readonly')
                if detector.log.error:self.vision_status_var.set('检测日志异常：'+detector.log.error)
        writer=self._vision_snapshot_worker
        if writer is not None and not writer.is_alive():
            self._vision_snapshot_worker=None
            self.log('检测结果保存失败：'+self._vision_snapshot_error if self._vision_snapshot_error else
                     f'检测结果已保存：{self._vision_snapshot_path}')
        if self._vision_detector is not None or self._vision_snapshot_worker is not None:
            interval=8 if detector is not None and getattr(detector,'inspection_enabled',True) is False else 50
            self._vision_poll_id=self.root.after(interval,self._poll_realtime_vision)

    def stop_realtime_detection(self):
        if getattr(self,"_e1_active",None):
            from .e1_panel import stop
            stop(self)
        finder=getattr(self,'_finder',None)
        if finder is not None:finder.stop()
        session=getattr(self,'_recording_vision',None)
        if session is not None and session['data']['status']=='recording':
            session['data']['errors'].append('detection_manually_stopped_during_recording')
            self._write_recording_vision(session)
        self._vision_selecting=False;self._vision_select_start=None
        self._vision_accepting=False;self._vision_latest_result=None;self._same_frame_results=();self.vision_view_var.set('原图')
        self._vision_region_results.clear()
        self._vision_region_previous.clear();self._vision_region_rates.clear();self._vision_last_regions=None
        if self._vision_detector is not None:self._vision_detector.stop()
        self._sync_readonly_button()
        self.vision_status_var.set('检测已停止')
        if hasattr(self,'vision_mode_combo'):self.vision_mode_combo.config(state='readonly')

    def _stop_realtime_for_close(self):
        self.stop_realtime_detection()
        detector=self._vision_detector;writer=self._vision_snapshot_worker
        saving=self._recording_vision is not None and self._recording_vision['data']['status']=='saving_detection'
        finder=getattr(self,'_finder',None)
        waiting=bool(saving or (finder is not None and finder.worker.is_alive())
                     or (detector is not None and detector.worker.is_alive()) or (writer is not None and writer.is_alive()))
        if not waiting and self._vision_poll_id is not None:
            self.root.after_cancel(self._vision_poll_id);self._vision_poll_id=None
        return waiting

    @staticmethod
    def _vision_render_bgr(result,mode):
        if mode=='Mask':return cv2.cvtColor(result.mask,cv2.COLOR_GRAY2BGR)
        image=result.packet.image_bgr.copy()
        contours,_=cv2.findContours(result.mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        offset=result.roi[:2] if result.mask.shape!=result.packet.image_bgr.shape[:2] else (0,0)
        cv2.drawContours(image,contours,-1,(30,210,30),2,offset=offset)
        for part in result.components:
            x,y=(round(v) for v in part['centroid_px'])
            cv2.drawMarker(image,(x,y),(0,170,255),cv2.MARKER_CROSS,10,1)
        x,y,w,h=result.roi;cv2.rectangle(image,(x,y),(x+w-1,y+h-1),(255,150,0),2)
        return image

    def _vision_view_changed(self):
        if self.vision_view_var.get()=='原图':
            image=self.latest_camera_frame_bgr
            if image is not None:self._show_camera_bgr(image)
            return
        result=self._vision_latest_result
        if self.vision_mode_var.get() in ('多滴同帧','储液池跟随'):
            group=getattr(self,'_same_frame_results',())
            if group and all(self._fresh_overlay(r) for r in group):
                self._vision_display_frame_id=group[0].packet.frame_id
                self._show_camera_bgr(group[0].packet.image_bgr,observation=group)
            elif self.latest_camera_frame_bgr is not None:
                self._vision_display_frame_id=None;self._show_camera_bgr(self.latest_camera_frame_bgr)
            return
        if self.vision_mode_var.get()=='单任务':
            if self._fresh_overlay(result) and result.mask is not None:
                self._vision_display_frame_id=result.packet.frame_id
                self._show_camera_bgr(result.packet.image_bgr,observation=result)
            elif self.latest_camera_frame_bgr is not None:self._show_camera_bgr(self.latest_camera_frame_bgr)
            return
        if result is not None and result.mask is not None:
            self._vision_display_frame_id=result.packet.frame_id
            self._show_camera_frame(cv2.cvtColor(self._vision_render_bgr(result,self.vision_view_var.get()),cv2.COLOR_BGR2RGB))

    def _fresh_overlay(self,result):
        if result is None or not self._vision_accepting:return False
        if not hasattr(result,'region_id'):return True
        p=result.packet; current=self._latest_camera_packet
        ns=getattr(p.timing,'receive_perf_counter_ns',None)
        return bool(result.data_valid and ns is not None and 0<=time.perf_counter_ns()-ns<=250_000_000
                    and current and p.capture_key[0]==current.capture_key[0]
                    and self._packet_domain(p)==self._packet_domain(current))

    def _locate_vision_chip(self):
        if self._vision_binding is None or self._vision_detector is not None:
            self._select_vision_roi();return
        packet=self._latest_camera_packet
        if packet is None:self.vision_status_var.set('请先开启相机预览');return
        try:roi=self._vision_binding.chip_roi(packet)
        except ValueError as exc:
            self._vision_roi=None;self._vision_chip_domain=None
            self.vision_status_var.set('定位拒绝：'+str(exc));return
        self._vision_roi=roi;self._vision_selecting=False;self._vision_select_start=None
        self._vision_chip_domain=(packet.video_id,packet.image_bgr.shape)
        self.vision_view_var.set('原图');self._show_camera_bgr(packet.image_bgr)
        self.vision_status_var.set('已按当前配准定位420个电极，请核对蓝框后添加观察区')

    def _select_vision_roi(self):
        if self._vision_detector is not None:
            self.vision_status_var.set('请先停止检测再修改整芯片范围');return
        if self.latest_camera_frame_bgr is None:
            self.vision_status_var.set('请先开启相机预览');return
        self.vision_view_var.set('原图');self._vision_view_changed();self._vision_selecting=True
        self._vision_selection_role='inspection'
        self.vision_status_var.set('在图像上拖选包含核心及外围电极的完整芯片范围')

    def _reset_vision_roi(self):
        if self._vision_detector is not None:
            self.vision_status_var.set('请先停止检测再修改范围');return
        self._vision_roi=None;self._vision_chip_domain=None;self._vision_selecting=False
        self.vision_status_var.set('完整原图检测范围 · 未配准')

    def _camera_native_point(self,event):
        geometry=getattr(self,'_camera_display_geometry',None)
        if geometry is None:return None
        width,height,shown_w,shown_h=geometry
        x0=(self.camera_label.winfo_width()-shown_w)/2; y0=(self.camera_label.winfo_height()-shown_h)/2
        if not (x0<=event.x<x0+shown_w and y0<=event.y<y0+shown_h):return None
        return min(width-1,int((event.x-x0)*width/shown_w)),min(height-1,int((event.y-y0)*height/shown_h))

    def _vision_roi_press(self,event):
        if self._vision_detector is not None:return
        if not self._vision_selecting:return
        self.camera_label.focus_set()
        if self._vision_selection_role=='picked_pair':
            self._picked_pair_click(event);return
        if self._vision_selection_role=='mix_target':
            self._mix_target_click(event);return
        if self._vision_selection_role=='outlet':
            self._outlet_click(event);return
        self._vision_select_start=self._camera_native_point(event)
        self._vision_drag_end=None

    def _vision_roi_motion(self,event):
        if self._vision_selecting and self._vision_select_start is not None:
            self._vision_drag_end=self._camera_native_point(event)

    def _vision_roi_release(self,event):
        if self._vision_detector is not None:return
        if not self._vision_selecting or self._vision_select_start is None:return
        self._vision_drag_end=None
        end=self._camera_native_point(event)
        if end is None:return
        start=self._vision_select_start
        x,y=min(start[0],end[0]),min(start[1],end[1])
        roi=(x,y,abs(start[0]-end[0])+1,abs(start[1]-end[1])+1)
        if self._vision_selection_role=='watch':
            from dmf.vision.task_regions import contains_roi
            if self.vision_mode_var.get()=='多滴同帧':
                if (max(roi[2:])>384 or (self._vision_roi and not contains_roi(self._vision_roi,roi))
                        or any(min(x+roi[2],a+w)>max(x,a) and min(y+roi[3],b+h)>max(y,b)
                               for a,b,w,h in (r.roi for r in self._vision_pixel_regions))):
                    self._vision_select_start=None
                    self.vision_status_var.set('请重框：每滴一个不重叠的小框，在芯片范围内，原图不超过 384×384');return
                self._watch_domain=self._packet_domain(self._latest_camera_packet)
            if self.vision_mode_var.get()=='单任务':
                if self._vision_roi is not None and not contains_roi(self._vision_roi,roi):
                    self.vision_status_var.set('观察区越出芯片范围，请在芯片框内重新拖选')
                    self._vision_select_start=None;return
                self._vision_pixel_regions.clear()
                self._watch_domain=self._packet_domain(self._latest_camera_packet)
            if len(self._vision_pixel_regions)>=PriorityVisionDetector.MAX_REGIONS:
                self._vision_selecting=False;self._vision_select_start=None
                self.vision_status_var.set('最多8个观察区，请先清空或加载新配置');return
            self._vision_watch_number+=1
            name=f'watch{self._vision_watch_number}'
            while any(r.region_id==name for r in self._vision_pixel_regions):
                self._vision_watch_number+=1;name=f'watch{self._vision_watch_number}'
            self._vision_pixel_regions.append(TaskRegion(name,roi));self.vision_region_var.set(name)
            self._update_vision_region_choices()
            message=f'观察区 {name} {roi} · 未配准，只检测记录'
            if self.vision_mode_var.get()=='单任务':
                from dmf.vision.whole_chip_geometry import CORE_STRIDE
                tiles=((roi[2]+CORE_STRIDE-1)//CORE_STRIDE)*((roi[3]+CORE_STRIDE-1)//CORE_STRIDE)
                if tiles>1:message+=f' · {tiles} 个计算块；如需实时轮廓，请尽量只框相邻源、目标电极'
        else:
            self._vision_roi=roi;message=f'整芯片范围 {roi} · 请确认包含全部电极 · 未配准'
            p=self._latest_camera_packet
            self._vision_chip_domain=(p.video_id,p.image_bgr.shape) if p is not None else None
        self._vision_selecting=False;self._vision_select_start=None
        self.vision_status_var.set(message)
        self._show_camera_bgr(self.latest_camera_frame_bgr)

    def save_vision_result(self):
        result=self._vision_latest_result;detector=self._vision_detector
        if result is None or result.mask is None or detector is None or self._vision_snapshot_worker is not None:return False
        folder=detector.output/'snapshots'/str(time.time_ns())
        self._vision_snapshot_error='';self._vision_snapshot_path=folder
        def save():
            try:
                folder.mkdir(parents=True,exist_ok=False)
                for name,image in [('source.png',result.packet.image_bgr),('mask.png',result.mask),
                                   ('overlay.png',self._vision_render_bgr(result,'叠加'))]:
                    if not write_image(folder/name,image):raise OSError('PNG write failed: '+name)
                metadata=dict(frame_id=result.packet.frame_id,capture_identity=result.packet.capture_identity,
                    source_timestamp_s=result.packet.timestamp_s,timestamp_source=result.packet.timestamp_source,
                    timing=asdict(result.packet.timing) if result.packet.timing else None,roi=result.roi,
                    processing_ms=result.processing_ms,components=result.components,backend=result.backend,
                    source_frame_only=True,calibration_bound=False,control_output=False)
                if hasattr(result,'region_id'):
                    metadata.update(region_id=result.region_id,epoch=result.epoch,kind=result.kind,
                        data_valid=result.data_valid,identity_verified=False,control_eligible=False,
                        mask_coordinate_frame='roi_local',mask_offset_xy=result.roi[:2],
                        binding_sha256=result.binding_sha256,source_electrode=result.source_electrode,
                        target_electrode=result.target_electrode)
                (folder/'snapshot.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2),encoding='utf-8')
            except Exception as exc:self._vision_snapshot_error=str(exc)
        self._vision_snapshot_worker=threading.Thread(target=save,name='vision-snapshot-writer',daemon=True)
        self._vision_snapshot_worker.start();self._poll_realtime_vision();return True
