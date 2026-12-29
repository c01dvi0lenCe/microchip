"""Independent fixed-dwell 2x2 single-drop motion; no merging or vision claim."""
from __future__ import annotations

import queue
import threading
import time
import tkinter as tk

from .timed_mixing import TimedMixing, reminder_ids, STUCK_ON_IDS, STUCK_OFF_IDS
from .open_loop_manual_controller import ManualTransaction
from .open_loop_sequence import StartupClear
from .zju_global import CheckpointHold, ResumeHold, DispenseCommand


class TimedMixingControllerMixin:
    def _init_timed_mixing(self):
        self.hardware_reminder_ids = reminder_ids()
        self.hardware_fault_types = {eid: '持续导通故障' for eid in STUCK_ON_IDS}
        self.hardware_fault_types.update({eid: '无法导通故障' for eid in STUCK_OFF_IDS})
        self.timed_mix_first_var = tk.IntVar(value=190)
        self.timed_mix_dwell_var = tk.DoubleVar(value=1.)
        self.timed_mix_cycles_var = tk.IntVar(value=2)
        self.timed_mix_status_var = tk.StringVar(value='固定时间开环 · 未启动')
        self._timed_mix_owned = False
        self._timed_mix_kind = 'single_square'
        self._timed_mix_step_requested = False
        self._timed_mix = None
        self._timed_mix_worker = None
        self._timed_mix_after_id = None
        self._timed_mix_results = queue.Queue()
        self._timed_mix_release_requested = False
        self._timed_mix_disconnect_requested = False

    def _build_timed_mixing_controls(self, parent):
        frame = tk.LabelFrame(parent, text='定时四宫格单滴移动（不依赖视觉到达）',
                              bg=self.colors['panel'], fg=self.colors['text'])
        frame.pack(fill='x', pady=(0, 5))
        row = tk.Frame(frame, bg=self.colors['panel'])
        row.pack(fill='x')
        for label, var, low, high, increment in (
                ('左上电极', self.timed_mix_first_var, 1, 379, 1),
                ('单步停留/s', self.timed_mix_dwell_var, .1, 60, .1),
                ('圈数', self.timed_mix_cycles_var, 1, 9999, 1)):
            tk.Label(row, text=label, bg=self.colors['panel']).pack(side='left', padx=(6, 3))
            tk.Spinbox(row, textvariable=var, from_=low, to=high, increment=increment,
                       width=6).pack(side='left')
        tk.Button(row, text='开始', command=self.start_timed_mixing).pack(side='left', padx=5)
        tk.Button(row, text='停止', command=self.stop_timed_mixing).pack(side='left')
        tk.Label(frame, textvariable=self.timed_mix_status_var, bg=self.colors['panel'],
                 fg=self.colors['muted']).pack(anchor='w', padx=7)

    def start_timed_mixing(self):
        if self._operator_only:
            self.log('请在手动电极页明确设置开环任务，旧默认四宫格入口不用于实物')
            return False
        if (self._timed_mix_owned or self._experiment_active or self.auto_running
                or self.planning_jobs.is_active or self.hardware_auto_owned
                or self.hardware_state_uncertain):
            self.log('四宫格移动未启动：任务占用或硬件状态未明确')
            return False
        if not self.is_simulation_mode() and not self.is_connected:
            self.log('四宫格移动未启动：请先连接串口并确认电极状态')
            return False
        with self.electrode_event_stream.lock:
            if self.electrode_event_stream.pending:
                self.log('四宫格移动未启动：已有未完成电极事务')
                return False
        try:
            seq = TimedMixing(self.timed_mix_first_var.get(), self.timed_mix_cycles_var.get(),
                              self.timed_mix_dwell_var.get())
        except (ValueError, TypeError, tk.TclError) as exc:
            self.log(f'四宫格移动参数错误：{exc}')
            return False
        active = self._active_electrode_ids()
        if active - {seq.route[0]}:
            self.log('四宫格移动未启动：请先关闭四宫格起点以外的活动电极')
            return False
        self._timed_mix = seq
        self._timed_mix_kind = 'single_square'
        self._timed_mix_mode = self.mode_var.get()
        self._timed_mix_owned = True
        self._timed_mix_release_requested = False
        self._timed_mix_disconnect_requested = False
        if set(seq.route) & self.hardware_reminder_ids:
            self.log('提醒：四宫格含故障／邻接提醒电极；持续导通故障不能由软件关闭命令证明已隔离')
        self.log(f'定时四宫格移动开始：{seq.route[:5]}，单步{seq.dwell_s:g}s；仅时间推进，不表示视觉到达')
        self._timed_mix_tick()
        return True

    def _timed_mix_send_line(self, command):
        # This worker path must never call Tk, connection toggles or GUI logs.
        ser = self.ser
        if not self.is_connected or ser is None:
            return False
        ser.write((command + '\r\n').encode('utf-8'))
        return True

    def _timed_mix_submit(self, eid):
        if self._timed_mix_kind=='pair_cycle':
            self.pair_controls.status.set('等待配对电极关闭回执' if eid==0 else '等待同步切换回执')
            changes=self._timed_mix.changes(eid)
        elif isinstance(eid, StartupClear):
            changes = {i: 0 for i in eid.ids}
        else:
            old = self._active_electrode_ids()
            targets = eid.active if isinstance(eid,(CheckpointHold,ResumeHold,DispenseCommand)) else (self._open_loop_composed_targets(self._timed_mix.index)
                       if self._timed_mix_kind == 'open_loop' else {eid})
            changes = {i: 0 for i in old - targets}
            changes.update({i: 1 for i in targets - old})
            if not changes:
                # Reassert an unchanged command frame through the usual ACK path.
                changes.update({i: 1 for i in targets})
        if self.is_simulation_mode():
            self._timed_mix_accept(eid, changes, time.monotonic())
            return
        self._timed_mix_start_transaction(eid, changes)

    def _timed_mix_start_transaction(self, eid, changes):
        if self._timed_mix_worker is not None:
            raise RuntimeError('An electrode transaction is already in flight')
        if self._timed_mix_kind == 'open_loop':
            self._open_loop_release_required = True
        self._timed_mix_inflight_changes = dict(changes)
        proof_until=getattr(self._timed_mix,'visual_send_until',None)
        if proof_until is not None:self._timed_mix.visual_send_until=None
        def work():
            try:
                if proof_until is not None and time.perf_counter_ns()>proof_until:
                    self._timed_mix_results.put((eid,changes,None,'vision_expired_before_send',time.monotonic()))
                    return
                result = self.electrode_transactions.apply_changes(changes)
                self._timed_mix_results.put((eid, changes, result, '', time.monotonic()))
            except Exception as exc:
                self._timed_mix_results.put((eid, changes, None, str(exc), time.monotonic()))
        self._timed_mix_worker = threading.Thread(target=work, name='timed-mix-transaction', daemon=True)
        self._timed_mix_worker.start()
        label = eid
        if self._timed_mix_kind == 'open_loop':
            projected = self._active_electrode_ids() - {i for i,state in changes.items() if not state}
            projected.update(i for i,state in changes.items() if state)
            label = sorted(projected)
        self.timed_mix_status_var.set(f'请求 {label} · 等待APPLIED')
        self._draw_matrix_canvas()

    def _timed_mix_accept(self, eid, changes, at, sequence=''):
        if isinstance(eid, ManualTransaction):
            if self._timed_mix_kind=='pair_cycle':
                self._timed_mix.manual_applied(changes)
                for i,on in changes.items():self.update_ui_only(i,on)
                self.log(f'互补外手动电极已确认：{changes}')
                return
            self._accept_open_loop_manual(eid, changes, at, sequence)
            return
        for changed, state in changes.items():
            self.update_ui_only(changed, state)
        self._timed_mix.applied(eid, at)
        if self._timed_mix_kind=='pair_cycle':
            seq=self._timed_mix
            if self._open_loop_state_rejection(seq.expected):
                self.hardware_state_uncertain=True
                seq.stop()
                self.log('互补停止：事务回执与预期导通集合不符')
                return
            if eid:
                self.pair_controls.status.set(f'{len(seq.pairs)} 组 · 第 {(seq.count+1)//2} 周期 · '
                    f'各组第 {eid} 格开 · {seq.hold*1000:g} ms')
            return
        prefix = '模拟生效' if self._timed_mix_mode == '仿真' else 'APPLIED已接收'
        if isinstance(eid, StartupClear):
            self.log(f'启动清理{prefix}：已关闭路径电极{sorted(eid.ids)}，未计入路径步或停留')
            self.open_loop_status_var.set(f'启动清理{prefix}；尚未开始首步')
            return
        label = sorted(self._active_electrode_ids()) if self._timed_mix_kind == 'open_loop' else eid
        if isinstance(eid,DispenseCommand):
            stage='保持出口和第二格，只关第一格' if eid.restoring else '保持出口、第一格并开启第二格'
            self.timed_mix_status_var.set(f'第 {eid.phase} 拍：{stage}命令{prefix}')
            self.log(f'第 {eid.phase} 拍：{stage}命令{prefix}，导通集合 {label}')
            self._open_loop_on_applied(eid,at)
            return
        self.timed_mix_status_var.set(f'{prefix} {label} · {self._timed_mix.index-1}/{len(self._timed_mix.route)-1}步')
        if getattr(self._timed_mix,'visual_enabled',False):
            self.log(f'视觉任务电极 {prefix}：电极{label}；从此拍重新采集到位证据')
        else:self.log(f'定时电极 {prefix}：电极{label}；从此计时{self._timed_mix.dwell_s:g}s')
        if self._timed_mix_kind == 'open_loop':
            self._open_loop_on_applied(eid, at)

    def _timed_mix_tick(self):
        if self._timed_mix_kind == 'single_cycle':
            return self._single_cycle_tick()
        if self._timed_mix_after_id is not None:
            self.root.after_cancel(self._timed_mix_after_id)
            self._timed_mix_after_id = None
        if not self._timed_mix_owned:
            return
        if (self._timed_mix_kind == 'open_loop' and self._open_loop_journal.error):
            self._timed_mix.stop()
            self.log(f'开环日志异常，停止后续步进：{self._open_loop_journal.error}')
        if self._timed_mix_kind in ('open_loop','pair_cycle') and self._timed_mix_mode != '仿真':
            with self.electrode_event_stream.lock:
                known = self.electrode_event_stream.known
            if not known or self.hardware_state_uncertain:
                self.hardware_state_uncertain = True
                self._timed_mix.stop()
                self.timed_mix_status_var.set('电极状态失去确认，停止后续步进')
        if self._timed_mix_mode != '仿真' and not self.is_connected:
            self.hardware_state_uncertain = True
            self._timed_mix.stop()
            self.timed_mix_status_var.set('连接中断 · 已取消后续步进')
        try:
            eid, changes, result, error, at = self._timed_mix_results.get_nowait()
        except queue.Empty:
            pass
        else:
            self._timed_mix_worker = None
            self._timed_mix_inflight_changes = {}
            if result is not None and result.applied:
                self._timed_mix_accept(eid, changes, at, getattr(result,'sequence',''))
            elif result is None and error=='vision_expired_before_send' and getattr(self._timed_mix,'visual_enabled',False):
                # The worker did not enter the serial client. No electrode has changed.
                seq=self._timed_mix
                seq.pending=seq._pending_requested_at=seq._pending_resume_anchor=None
                if seq.running and not seq.index:
                    seq.stop();self.log('初始保持提交前视觉证据过期；未发送事务，请重新核对起点')
                elif seq.running:
                    from .visual_execution import protective_hold
                    protective_hold(self,seq,'提交前证据过期，未发送事务')
            else:
                if isinstance(eid, ManualTransaction) and self._timed_mix_kind=='open_loop':
                    self._open_loop_manual_record('failed',eid,
                        sequence=getattr(result,'sequence',''),reason=error or getattr(result,'error','unknown'))
                    self._open_loop_manual_inflight = None
                self.hardware_state_uncertain = True
                self._timed_mix.stop()
                self.log(f'电极通信失败，状态未知：{error or getattr(result,"error","unknown")}')
                self.timed_mix_status_var.set('通信失败 · 状态未知')
        if not self._timed_mix.running and self._timed_mix_kind == 'open_loop':
            self._cancel_open_loop_manual('stopped_or_unknown')
        if not self._timed_mix.running and self._timed_mix_worker is None:
            self._finish_timed_mixing()
            return
        if self._timed_mix_worker is None:
            starting = self._timed_mix_kind == 'open_loop' and self._timed_mix.index == 0
            if starting and self._timed_mix_mode != '仿真':
                reason = self._open_loop_state_rejection(self._active_electrode_ids())
                if reason:
                    self._timed_mix.stop()
                    self.log(f'启动准备中止：{reason}')
                    self._cancel_open_loop_manual(reason)
                    self._finish_timed_mixing()
                    return
            if (self._shared_open_loop_manual() and (not starting or self._timed_mix.paused)
                    and self._dispatch_open_loop_manual()):
                self._timed_mix_after_id = self.root.after(20, self._timed_mix_tick)
                return
            if not self._timed_mix.running:
                self._finish_timed_mixing()
                return
            if self._timed_mix_kind == 'open_loop':
                seq=self._timed_mix;now=time.monotonic()
                if (getattr(seq,'pause_after_phase',False) and seq.index and seq.pending is None
                        and seq.transfer_ack_at is None):
                    seq.pause_after_phase=False
                    base=seq.plan.active_at(seq.index-1)
                    if self._open_loop_state_rejection(base) or self._active_electrode_ids()!=base:
                        seq.suspended=True
                        self.open_loop_status_var.set('暂停保护：当前电极与回执不符，不允许手动操作')
                    else:self._zju_enter_refill('refill_pause')
                once=getattr(seq,'operator_next',None)
                if (getattr(seq,'clock_enabled',False) and not seq.suspended and seq.pending is None
                        and seq.transfer_ack_at is None and 0<seq.index<seq.plan.length
                        and seq.deadline is not None and now>=seq.deadline):
                    base=seq.plan.active_at(seq.index-1)
                    reason=(('正在退出或通信不可用' if (not self.is_connected or self.hardware_state_uncertain
                            or self._timed_mix_disconnect_requested or self._timed_mix_release_requested) else '')
                            or seq.plan.limit_reason(seq.index,self._zju_limits) or self._open_loop_state_rejection(base)
                            or ('画布与回执不符' if self._active_electrode_ids()!=base else ''))
                    if reason or self._open_loop_journal.error:
                        seq.clock_enabled=False;seq.suspended=True
                        self.open_loop_status_var.set('定时步进保护暂停：'+(reason or '记录失败'))
                    else:self._timed_mix_step_requested=True
                if (once is not None and not seq.suspended and seq.pending is None
                        and seq.deadline is not None and now>=seq.deadline):
                    seq.operator_next=None
                    base=seq.plan.active_at(once-1)
                    if (seq.index!=once or self._open_loop_state_rejection(base) or self._active_electrode_ids()!=base
                            or seq.plan.limit_reason(once,self._zju_limits)):
                        self.log('人工单步取消：上下文、导通上限或回执状态改变')
                        seq.stop();self._finish_timed_mixing();return
                    self._open_loop_journal.step('operator_one_step',once,seq.plan.active_at(once),seq.plan.positions_at(once))
                    if self._open_loop_journal.error:
                        seq.stop();self._finish_timed_mixing();return
                    self._timed_mix_step_requested=True
                if getattr(seq,'visual_enabled',False):
                    from .visual_execution import next_visual_request,protective_hold
                    self._timed_mix_step_requested=False
                    try:eid=next_visual_request(self,seq,now)
                    except Exception as exc:
                        protective_hold(self,seq,f'视觉核对异常：{exc}');eid=None
                else:eid = seq.next_request(now, manual_step=self._timed_mix_step_requested)
            elif self._timed_mix_kind=='pair_cycle':
                seq=self._timed_mix
                if self._open_loop_state_rejection(seq.expected) or self._active_electrode_ids()!=seq.expected:
                    self.hardware_state_uncertain=True
                    self.log('互补停止：电极状态与回执不符')
                    seq.stop();self._finish_timed_mixing();return
                eid=seq.next_request(time.monotonic())
                if eid is None:
                    intent=seq.next_manual(self.hardware_reminder_ids)
                    if intent is not None:
                        self._timed_mix_start_transaction(intent,dict(intent.changes))
            else:
                eid = self._timed_mix.next_request(time.monotonic())
            if eid is not None:
                if self._timed_mix_kind == 'open_loop':
                    self._timed_mix_step_requested = False
                    if (isinstance(eid,DispenseCommand) and eid.restoring) or isinstance(eid,ResumeHold):
                        expected=self._timed_mix.active_id
                        reason=self._open_loop_state_rejection(expected)
                        if reason or self._active_electrode_ids()!=expected:
                            self.log('取消延迟恢复，未发新事务：'+(reason or '转移后的电极状态不匹配'))
                            self._timed_mix.stop()
                            self._finish_timed_mixing()
                            return
                    self._open_loop_on_request(eid)
                    if self._open_loop_journal.error:
                        self._timed_mix.stop()
                        self._finish_timed_mixing()
                        return
                self._timed_mix_submit(eid)
            elif self._timed_mix.complete:
                self._finish_timed_mixing()
                return
        self._timed_mix_after_id = self.root.after(20, self._timed_mix_tick)

    def stop_timed_mixing(self):
        if not self._timed_mix_owned:
            return
        if self._timed_mix_kind == 'single_cycle':
            return self._stop_single_electrode_cycle()
        if self._timed_mix_kind=='pair_cycle' and not self._timed_mix_release_requested:
            self._timed_mix.request_stop()
            self.pair_controls.status.set('正在停止：等待在途回执并关闭配对电极')
            self._timed_mix_tick()
            return
        self._timed_mix.stop()
        if self._timed_mix_kind == 'open_loop':
            self._cancel_open_loop_manual('operator_stop')
        if self._timed_mix_worker is not None:
            self.timed_mix_status_var.set('已停止后续步进 · 等待在途事务结果')
        else:
            self._finish_timed_mixing()

    def _finish_timed_mixing(self):
        self._timed_mix_owned = False
        if self._timed_mix_after_id is not None:
            self.root.after_cancel(self._timed_mix_after_id)
            self._timed_mix_after_id = None
        if self._timed_mix_kind=='pair_cycle':
            self.pair_controls.lock(False)
            if self.hardware_state_uncertain:
                self._open_loop_release_required=True
            status=('电极状态未知，请核查并全部关闭' if self.hardware_state_uncertain else
                    '配对电极已确认关闭，其余电极保持' if self._timed_mix.complete else '互补已中止')
            self.pair_controls.status.set(status)
            self.log('双极互补结束：'+status)
        elif not self.hardware_state_uncertain:
            self.timed_mix_status_var.set('定时循环完成 · 保持末电极' if self._timed_mix.complete else '已停止 · 保持最后生效电极')
        if self._timed_mix_release_requested:
            self._timed_mix_release_requested = False
            self.reset_all()
        if self._timed_mix_disconnect_requested:
            self._timed_mix_disconnect_requested = False
            self.toggle_connection()
        if self._timed_mix_kind == 'open_loop':
            self._open_loop_on_finish()

    def _draw_hardware_reminders(self, outline_only=False):
        from dmf.layout import cell_from_electrode_id
        for eid in self.hardware_reminder_ids:
            cell = cell_from_electrode_id(eid)
            self._draw_cell(cell, fill='' if outline_only else '#F6D5D5', outline='#B52E32', width=2)
            if not outline_only and self.buttons.get(eid, {}).get('state'):
                # Separate activation indicator: red reminder must remain visible.
                x0,y0,x1,y1=self._cell_rect(cell)
                self.matrix_canvas.create_oval(x1-6,y0+2,x1-2,y0+6,
                    fill=self.colors['btn_on'],outline=self.colors['btn_on'])
