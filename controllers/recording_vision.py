"""Recording/detection lifecycle only; never owns an electrode transaction."""
import json
import os
import threading
from pathlib import Path
import time
import tkinter as tk
import uuid

from dmf.recording import sidecar_paths


class RecordingVisionMixin:
    MODEL_LOAD_TIMEOUT_S = 120
    FIRST_MASK_TIMEOUT_S = 30

    def _init_recording_vision(self):
        self.recording_vision_var=tk.BooleanVar(value=False)
        self._recording_vision=None
        self._continuous_detection=False
        self._last_experiment=None

    def _lock_recording_options(self,locked):
        for name in ('btn_link','btn_watch','btn_outlet'):
            widget=getattr(self,name,None)
            if widget:widget.config(state='disabled' if locked else 'normal')

    def _open_last_recording(self):
        if self._last_experiment:
            try:os.startfile(str(self._last_experiment))
            except OSError as exc:self.log('无法打开实验目录：'+str(exc))

    def _offer_raw_only(self,reason):
        win=tk.Toplevel(self.root);win.transient(self.root);win.title('检测未就绪')
        choice=[]
        tk.Label(win,text=reason,wraplength=420,justify='left').pack(padx=14,pady=10)
        row=tk.Frame(win);row.pack(pady=8)
        tk.Button(row,text='取消',command=win.destroy).pack(side='left',padx=4)
        def raw():
            choice.append(True);win.destroy()
        tk.Button(row,text='仅录像',command=raw).pack(side='left',padx=4)
        win.grab_set();self.root.wait_window(win);return bool(choice)

    def _write_recording_vision(self,session):
        try:
            path=session['sidecar'];path.parent.mkdir(parents=True,exist_ok=True)
            temporary=path.with_suffix(path.suffix+'.tmp')
            temporary.write_text(json.dumps(session['data'],ensure_ascii=False,indent=2),encoding='utf-8')
            temporary.replace(path)
        except Exception as exc:
            self.log(f'录像检测索引保存失败：{exc}')
            session['data']['index_error']=str(exc)
            message='index_write_failed: '+str(exc)
            if message not in session['data']['errors']:session['data']['errors'].append(message)

    def _begin_linked_recording(self,path):
        if not getattr(self,'_operator_only',True):return False
        if self._recording_vision is not None:
            self.log('录像检测正在准备或保存，请稍候');return True
        continuous=getattr(self,'_continuous_detection',False) and self._vision_accepting
        if not continuous and not self.recording_vision_var.get():return False
        if getattr(self,'_vision_selecting',False):
            self.vision_status_var.set('请先完成出口定位或检测区域选择');return True
        if not continuous and hasattr(self,'_current_observation_regions'):
            try:self._current_observation_regions()
            except ValueError as exc:
                self.vision_status_var.set(str(exc));return True
        path=Path(path)
        self._lock_recording_options(True)
        session=dict(sidecar=path.with_suffix('.vision-session.json'),video=path,detector=None,
            deadline=time.monotonic()+self.MODEL_LOAD_TIMEOUT_S,data=dict(schema='dmf_recording_vision_v1',
                experiment_id=uuid.uuid4().hex,video=str(path),status='preparing_detection',
                control_output=False,arrival_evaluated=False,errors=[],
                button_start_monotonic_ns=time.monotonic_ns(),
                recording_sidecars={k:str(v) for k,v in sidecar_paths(path).items()},
                boundary_semantics='host command acknowledgement; not exposure or physical AM output'))
        self._recording_vision=session
        self.btn_camera_record.config(state='disabled')
        detector=self._vision_detector
        if continuous:
            from dmf.vision.recording_segment import RecordingSegment
            directory=path.with_suffix('.detection')
            if directory.exists():directory=directory.with_name(directory.name+'_'+uuid.uuid4().hex[:8])
            try:
                clip=RecordingSegment(directory,detector)
            except Exception as exc:
                self._recording_vision=None;self._lock_recording_options(False)
                self.btn_camera_record.config(state='normal')
                if self._offer_raw_only('本段检测记录无法建立：'+str(exc)):
                    self._submit_camera_recording_command('start_recording',path)
                return True
            session.update(detector=detector,segment=clip)
            detector.recording_segment=clip
            data=session['data']
            data.update(status='recording_start_pending',continuous_detection=True,
                        detection_directory=str(directory),recording_request_monotonic_ns=time.monotonic_ns())
            if getattr(self,'_shadow_setup',None):
                from .shadow_trial import start_trial
                try:start_trial(self,session)
                except Exception as exc:
                    data['errors'].append('shadow_setup_failed: '+str(exc))
                    self.log('只读验收未启动，录像继续：'+str(exc))
            if getattr(self,'_outlet_tracks',{}):
                from dataclasses import asdict
                data['tracking_at_request']={k:dict(seed=asdict(t.seed),state=t.state,
                    last_center=t.center,roi=t.region.roi) for k,t in self._outlet_tracks.items()}
            if getattr(self,'_mix_pair',()):
                from dmf.vision.reservoir_watch import mix_region_id
                data['planned_mix_regions']=dict(separate=list(self._mix_pair),
                    joint=mix_region_id(self._outlet_seeds.values()),target_px=self._mix_target)
            self._write_recording_vision(session)
            self._submit_camera_recording_command('start_recording',path)
            return True
        if detector is None:
            if not self.start_realtime_detection(save_masks=True):
                session['data']['errors'].append('detection_start_failed: '+self.vision_status_var.get())
        elif not self._vision_accepting:
            session['data']['errors'].append('previous_detector_still_stopping')
            detector=None
        session['detector']=self._vision_detector if detector is not None or self._vision_accepting else None
        if session['detector'] is not None:
            session['detector'].save_masks=True
            session['data']['detection_directory']=str(session['detector'].output)
        self._write_recording_vision(session)
        self._wait_recording_vision(session)
        return True

    def _wait_recording_vision(self,session):
        if self._recording_vision is not session:return
        if session['data']['status']!='preparing_detection':return
        if not self.camera_running:
            self._abort_recording_vision('camera_closed_during_preparation');return
        detector=session['detector']
        data=session['data']
        now=time.monotonic()
        reason=''
        if detector is None:reason='detector_not_ready'
        elif detector.error:reason=detector.error
        elif not detector.worker.is_alive():reason='detector_stopped_during_preparation'
        else:
            if detector.ready and 'model_ready_observed_monotonic_ns' not in data:
                data['model_ready_observed_monotonic_ns']=time.monotonic_ns()
                session['deadline']=now+self.FIRST_MASK_TIMEOUT_S
                self._write_recording_vision(session)
            completed=(detector.group_completed if getattr(detector,'same_frame_groups',False) is True
                       else getattr(detector,'completed',None))
            if not detector.ready or completed==0:
                loading=not detector.ready
                if now<session['deadline']:
                    stage='正在加载检测模型' if loading else '模型已就绪，正在检测所选区域的第一帧'
                    self.vision_status_var.set(stage+'｜尚未开始录像')
                    self.root.after(50,lambda:self._wait_recording_vision(session));return
                reason='model_load_timeout' if loading else 'first_mask_timeout'
        if reason:
            session['data']['errors'].append(reason)
            if detector is not None:detector.stop();self._vision_accepting=False
            message={'model_load_timeout':'检测模型加载超时，请检查视觉环境和模型包',
                     'first_mask_timeout':'模型已就绪，但检测区未能产生完整掩膜。请检查预览，并尝试只框住相邻源、目标电极'}.get(
                         reason,'；'.join(session['data']['errors']))
            proceed=self._offer_raw_only('未能启动液滴检测：'+message)
            if self._recording_vision is not session or not self.camera_running:return
            if not proceed:
                session['data']['status']='cancelled';self._write_recording_vision(session)
                self._recording_vision=None;self._lock_recording_options(False)
                self.btn_camera_record.config(state='normal');self.vision_status_var.set('已取消，未开始录像')
                return
            session['data']['raw_only_accepted']=True
            self.vision_status_var.set('仅录像｜检测未启用')
        session['data']['status']='recording_start_pending'
        session['data']['recording_request_monotonic_ns']=time.monotonic_ns()
        self._write_recording_vision(session)
        self._submit_camera_recording_command('start_recording',session['video'])

    def _recording_vision_started(self,path):
        self._lock_recording_options(True)
        session=self._recording_vision
        if session is None:
            self.vision_status_var.set('录像中｜仅录像');return
        actual=Path(path)
        session.update(video=actual,sidecar=actual.with_suffix('.vision-session.json'))
        session['data'].update(video=str(actual),recording_sidecars={k:str(v) for k,v in sidecar_paths(actual).items()})
        session['data'].update(status='recording',recording_start_ack_monotonic_ns=time.monotonic_ns())
        if getattr(self,'_contact_setup',None):
            from .contact_trial import start
            if 'segment' in session:start(self,session)
            else:self._contact_setup=None
        detector=session['detector']
        from .e1_panel import link_recording
        link_recording(self,session)
        session['data']['detector_counts_at_recording_start']={
            k:getattr(detector,k,None) for k in ('completed','scan_completed','failed')}
        self._write_recording_vision(session)

    def _recording_vision_stopping(self):
        session=self._recording_vision
        if session is None:return
        if 'segment' in session:
            from .contact_trial import finish
            finish(self,session)
            from .shadow_trial import finish_trial
            finish_trial(self,session)
            session['data'].setdefault('recording_stop_request_monotonic_ns',time.monotonic_ns())
            return
        session['data'].setdefault('detection_input_cutoff_monotonic_ns',time.monotonic_ns())
        self._vision_accepting=False
        self._vision_latest_result=None
        self._same_frame_results=()
        detector=session['detector']
        if detector is not None:detector.finish()
        self._write_recording_vision(session)

    def _recording_vision_finished(self,path,error='',acknowledged=True):
        session=self._recording_vision
        if session is None:
            self._lock_recording_options(False)
            if path and not error:self._set_finished_experiment(path)
            return
        if session['data']['status']=='saving_detection':return
        self._recording_vision_stopping()
        if error:session['data']['errors'].append(error)
        session['data'].update(status='saving_detection',recording_end_observed_monotonic_ns=time.monotonic_ns())
        if acknowledged and not error:session['data']['recording_stop_ack_monotonic_ns']=time.monotonic_ns()
        self._write_recording_vision(session)
        self.btn_camera_record.config(state='disabled')
        if 'segment' in session:
            self._save_continuous_segment(session)
            return
        self._poll_recording_vision_saved(session)

    def _save_continuous_segment(self,session):
        from dmf.vision.session_review import recording_summary
        clip=session['segment'];detector=session['detector'];data=session['data']
        detector.recording_segment=None
        clip.seal()
        clip.manifest['model_manifest']=getattr(detector.predictor,'manifest',{})
        data['segment_sealed_monotonic_ns']=time.monotonic_ns()
        if detector.error:data['errors'].append(detector.error)
        def save():
            try:
                data['errors'].extend(clip.finish(session['video']))
                data['summary']=recording_summary(session['video'],clip.output)
                if data.get('contact_trial'):
                    from .contact_trial import attach_avi,write_events
                    attach_avi(data['contact_trial'],sidecar_paths(session['video'])['timestamps'])
                    contact_csv=session['video'].with_suffix('.contact-events.csv')
                    write_events(contact_csv,data['contact_trial']['events'])
                    data['contact_events_csv']=str(contact_csv)
                    if any(not e['avi_window_complete'] for e in data['contact_trial']['events']):
                        data['errors'].append('contact_evidence_missing_from_avi')
                trial=data.get('shadow_step') or {}
                if trial.get('proposal'):
                    from .shadow_trial import avi_evidence
                    trial['avi_window']=avi_evidence(sidecar_paths(session['video'])['timestamps'],trial['proposal'])
                    if not trial['avi_window']:data['errors'].append('shadow_window_missing_from_recording')
                if clip.manifest['auto_move']:
                    data['visual_evidence']='local_masks' if data['summary']['journaled_masks_on_avi'] else 'no_local_masks'
                elif not data['summary']['task_attempts_on_avi']:
                    data['errors'].append('no_frames_matched_avi')
                if data['summary']['region_rows_on_avi']!=clip.rows:
                    data['errors'].append('detection_rows_without_recorded_frame')
                if data['summary']['local_recording_drops'] or data['summary']['sdk_missing']:
                    data['errors'].append('recording_discontinuous')
            except Exception as exc:data['errors'].append('segment_save_failed: '+str(exc))
        worker=threading.Thread(target=save,name='continuous-clip-save')
        worker.start()
        def poll():
            if worker.is_alive():self.root.after(50,poll)
            else:self._finish_recording_index(session)
        poll()

    def _poll_recording_vision_saved(self,session):
        if self._recording_vision is not session:return
        detector=session['detector']
        if detector is not None and detector.worker.is_alive():
            self.root.after(50,lambda:self._poll_recording_vision_saved(session));return
        if detector is not None:
            error=detector.error or detector.log.error
            if error:session['data']['errors'].append(error)
            session['data']['detector_counts_at_close']={
                k:getattr(detector,k,None) for k in ('completed','scan_completed','failed')}
            initial=session['data'].get('detector_counts_at_recording_start',{}).get('failed') or 0
            if getattr(detector,'failed',0)>initial:session['data']['errors'].append('detector_has_failed_frames; inspect detector CSV')
            session['data']['latest_slot_overwrites_session']=getattr(detector,'queue_overwrites',None)
            session['data']['result_overwrites_session']=getattr(detector,'result_overwrites',None)
            if not (detector.output/'manifest.json').exists():
                session['data']['errors'].append('detector_final_manifest_missing')
        if (detector is not None and (detector.output/'returns.csv').exists()
                and Path(session['video']).with_suffix('.recording.json').exists()):
            from dmf.vision.session_review import recording_summary
            def summarize():
                try:session['data']['summary']=recording_summary(session['video'],detector.output)
                except Exception as exc:session['data']['errors'].append('summary_failed: '+str(exc))
            worker=threading.Thread(target=summarize,name='recording-session-review')
            worker.start()
            def await_summary():
                if worker.is_alive():self.root.after(50,await_summary)
                else:self._finish_recording_index(session)
            await_summary();return
        self._finish_recording_index(session)

    def _finish_recording_index(self,session):
        if self._recording_vision is not session:return
        session['data'].update(status='incomplete' if session['data']['errors'] else 'saved',
            saved_monotonic_ns=time.monotonic_ns())
        self._write_recording_vision(session)
        self._recording_vision=None
        self._lock_recording_options(False)
        self._set_finished_experiment(session['video'])
        if session['data']['errors']:self.vision_status_var.set('记录不完整｜请打开本次实验查看原因')
        elif 'segment' in session and self._vision_accepting:self.vision_status_var.set('本段已保存｜持续检测中')
        if self.camera_running:self.btn_camera_record.config(state='normal')
        self.log(f"录像及检测索引已保存：{session['sidecar']}"+
                 ('；检测/录像有缺失，请查看errors' if session['data']['errors'] else ''))

    def _set_finished_experiment(self,path):
        if not Path(path).is_file():return
        self._last_experiment=Path(path).resolve().parent
        if hasattr(self,'btn_last_experiment'):self.btn_last_experiment.config(state='normal')
        self.vision_status_var.set('本段已结束｜实验文件已保存')

    def _abort_recording_vision(self,reason):
        session=self._recording_vision
        if session is None:return
        if session['data']['status']=='saving_detection':return
        session['data']['errors'].append(reason)
        self._recording_vision_finished(session['video'],acknowledged=False)
