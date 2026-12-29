"""STM32 serial transport, electrode commands, logging, and shutdown."""

from __future__ import annotations

from .common import (
    HardwareProtocol,
    LOG_TRIM_BATCH,
    MAX_LOG_LINES,
    cell_from_electrode_id,
    electrode_id,
    messagebox,
    serial,
    time,
    tk,
)
from dmf.recording import clock_stamp


class HardwareRuntimeMixin:
    def _update_mode_ui(self):
        if self._operator_only:
            self.root.title('数字微流控上位机 · 真实实验操控')
            self.port_combobox.config(state='readonly')
            self.btn_refresh.config(state='normal');self.btn_connect.config(state='normal')
            self._set_connection_state(self.is_connected,self.port_combobox.get())
            if not self.camera_running:self.camera_label.config(image='',text=self._camera_idle_text())
            return
        self.root.title(f"数字微流控视觉平台 - {self.rows}x{self.cols} {self.mode_var.get()}上位机")
        if self.is_simulation_mode():
            self.port_combobox.config(state="disabled")
            self.btn_refresh.config(state="disabled")
            self.btn_connect.config(state="disabled")
            self._set_connection_state(False)
            self.auto_status_label.config(text="闭环: 仿真待机", fg=self.colors["muted"])
        else:
            self.port_combobox.config(state="readonly")
            self.btn_refresh.config(state="normal")
            self.btn_connect.config(state="normal")
            self._set_connection_state(self.is_connected, self.port_combobox.get())
            self.auto_status_label.config(text="闭环: 实物待机（MVS 相机可直接预览）", fg=self.colors["muted"])
        self._update_simulation_control_visibility()
        self._update_tool_options()
        if not self.camera_running:
            self.camera_label.config(image="", text=self._camera_idle_text())
            self.camera_label.image = None

    def _update_simulation_control_visibility(self):
        if not hasattr(self, "sim_param_row"):
            return
        self.debug_tests_visible = False
        self.debug_test_row.pack_forget()
        if self.is_simulation_mode():
            if not self.sim_param_row.winfo_manager():
                self.sim_param_row.pack(fill="x", padx=10, pady=(0, 4), before=self.metrics_row)
            if not self.sim_step_row.winfo_manager():
                self.sim_step_row.pack(fill="x", padx=10, pady=(0, 4), before=self.sim_param_row)
        else:
            self.sim_step_row.pack_forget()
            self.sim_param_row.pack_forget()
        if hasattr(self, "btn_toggle_debug_tests"):
            self.btn_toggle_debug_tests.config(text="显示测试")

    def _set_connection_state(self, connected, port_name=""):
        self.is_connected = connected
        if not connected and hasattr(self, 'electrode_event_stream'):
            self.electrode_event_stream.emit(dict(event='state_unknown', **clock_stamp(),
                error='serial disconnected'))
        if self.is_simulation_mode() and not connected:
            self.btn_connect.config(text="打开串口", bg=self.colors["accent"], activebackground=self.colors["accent_hover"])
            self.connection_badge.config(text="● 仿真模式", fg=self.colors["accent"])
        elif connected:
            self.btn_connect.config(text="关闭串口", bg=self.colors["success"], activebackground=self.colors["success_hover"])
            self.connection_badge.config(text=f"● 已连接 {port_name}", fg="#23695F")
        else:
            self.btn_connect.config(text="打开串口", bg=self.colors["accent"], activebackground=self.colors["accent_hover"])
            self.connection_badge.config(text="● 未连接", fg="#A33F3F")

    def _set_active_count(self, count):
        self.active_channels = count
        fg = self.colors["accent"] if count > 0 else self.colors["muted"]
        self.active_count_label.config(text=f"已开启 {count}/{self.total_channels}", fg=fg)

    def refresh_ports(self):
        ports = [p.device for p in serial.tools.list_ports.comports()]
        self.port_combobox["values"] = ports
        if ports:
            current = self.port_combobox.get()
            if current not in ports and self.port_combobox.cget("state") != "disabled":
                self.port_combobox.current(0)
            self.log(f"检测到 {len(ports)} 个串口")
        else:
            self.port_combobox.set("")
            self.log("未检测到可用串口")

    def toggle_connection(self):
        if getattr(self, '_timed_mix_owned', False):
            self._timed_mix_disconnect_requested = True
            self.stop_timed_mixing()
            return
        if self._experiment_active:
            return
        if self.is_simulation_mode():
            self.log("仿真模式不需要打开串口")
            return

        if not self.is_connected:
            try:
                port = self.port_combobox.get()
                if not port:
                    messagebox.showwarning("提示", "请选择串口")
                    return
                self.ser = serial.Serial(port, 115200, timeout=0.5)
                try:
                    self.ser.reset_input_buffer()
                    self.ser.reset_output_buffer()
                except Exception:
                    pass
                self._set_connection_state(True, port)
                if not self.electrode_transactions.all_off():
                    self.hardware_state_uncertain = True
                    self.log(f"连接到 {port}，但会话同步 ALL_OFF 未确认，已断开")
                    self.ser.close()
                    self._set_connection_state(False)
                    return
                self.hardware_state_uncertain = False
                self.hardware_auto_owned = False
                self._open_loop_release_required = False
                self._clear_local_electrode_display()
                self.log(f"成功连接到 {port}，STM32 已确认 ALL_OFF，会话序列已同步")
            except Exception as exc:
                messagebox.showerror("错误", str(exc))
        else:
            if not self._release_open_loop_hardware():
                return
            if self.ser:
                self.ser.close()
            self._set_connection_state(False)
            self.log("串口已断开")

    def send_command(self, command, log_send=True):
        if self._experiment_active:
            self.log("第二章实验运行中，手动串口命令已锁定")
            return False
        if self.is_simulation_mode():
            if log_send:
                self.log(f"仿真执行 -> {command}")
            return True

        if self.is_connected and self.ser:
            full_cmd = command + "\r\n"
            try:
                self.ser.write(full_cmd.encode("utf-8"))
                if log_send:
                    self.log(f"发送 -> {command}")
                return True
            except Exception as exc:
                self.log(f"发送出错: {exc}")
                self.toggle_connection()
                return False

        if log_send:
            self.log(f"未发送(串口未连接) -> {command}")
        return False

    def _send_transaction_line(self, command):
        import threading
        if threading.current_thread() is getattr(self, '_timed_mix_worker', None):
            return self._timed_mix_send_line(command)
        return self.send_command(command, log_send=False)

    def _submit_auto_electrode_changes(self, changes):
        if self.is_simulation_mode() or not changes:
            return True
        result = self.electrode_transactions.apply_changes(changes)
        if result.applied:
            self.hardware_auto_owned = True
            self.log_feedback(
                "批量提交",
                f"事务 {result.sequence} 已在扫描帧边界生效，尝试 {result.attempts} 次",
                key="electrode_transaction_applied",
                interval_s=0.2,
            )
            return True

        self.auto_running = False
        emergency_off = self.electrode_transactions.all_off()
        if emergency_off:
            self.hardware_state_uncertain = False
            self.hardware_auto_owned = False

            self._open_loop_release_required = False
            self._clear_local_electrode_display()
            status = "闭环: 通信失败，已安全全关"
        else:
            self.hardware_state_uncertain = True
            self.hardware_auto_owned = True
            status = "闭环: 通信中断，硬件状态未知"
        self.auto_status_label.config(text=status, fg=self.colors["danger"])
        self.log_feedback(
            "通信保护",
            f"事务 {result.sequence} 未确认生效：{result.error}；"
            + ("已确认 ALL_OFF" if emergency_off else "ALL_OFF 也未确认，禁止手动操作"),
            force=True,
        )
        return False

    def toggle_electrode(self, eid):
        if self.auto_running:
            self.log("闭环运行中，手动电极操作已忽略")
            return
        if self._shared_open_loop_manual():
            return self._apply_manual_electrode_changes({eid: 1-self.buttons[eid]['state']})
        if self._hardware_manual_control_blocked():
            return
        if hasattr(self, 'single_cycle_electrode_var'):
            self.single_cycle_electrode_var.set(str(eid))
        current_state = self.buttons[eid]["state"]
        new_state = 1 if current_state == 0 else 0
        self._set_electrode_state(eid, new_state)

    def _active_electrode_ids(self):
        return {eid for eid, info in self.buttons.items() if info["state"] == 1}

    def _set_electrode_state(self, eid, state, log_send=True):
        if eid not in self.buttons:
            return
        state = 1 if state else 0
        if self.buttons[eid]["state"] == state:
            return
        self._apply_manual_electrode_changes({eid: state}, log_send=log_send)


    def manual_toggle_electrode(self, cell, additive=False):
        if self.auto_running:
            self.log("闭环运行中，手动电极操作已忽略")
            return
        if self._timed_mix_owned and self._timed_mix_kind=='pair_cycle':
            i=electrode_id(*cell)
            if (not self.is_connected or self.hardware_state_uncertain or self._timed_mix_release_requested
                    or self._timed_mix_disconnect_requested or not self._timed_mix.enqueue(i,self.hardware_reminder_ids)):
                self.log(f'电极 {i} 未切换：互补占用、状态未确认或受保护');return False
            self._timed_mix_tick();return True
        if self._timed_mix_owned and self._timed_mix_kind=='single_cycle':
            self.log('定时循环占用电极，手动操作已忽略')
            return
        eid = electrode_id(cell[0], cell[1], self.cols)
        if hasattr(self, 'single_cycle_electrode_var'):
            self.single_cycle_electrode_var.set(str(eid))
        active_ids = self._active_electrode_ids()
        current_state = self.buttons[eid]["state"]

        if self._shared_open_loop_manual():
            return self._apply_manual_electrode_changes({eid: 0 if current_state else 1})

        if self._operator_only and not self._timed_mix_owned:
            if self._idle_switch_blocked():
                self.open_loop_status_var.set('任务或空背景采集中，未改变电极');return False
            reason=('串口未连接' if not self.is_connected else
                    '硬件状态未知' if self.hardware_state_uncertain else self._open_loop_state_rejection(active_ids))
            if not current_state and not reason:
                if eid in self.hardware_reminder_ids:reason='故障或保护电极不可点亮'
                elif len(active_ids)>=50:reason='已达 50 极上限'
            if reason:
                self.open_loop_status_var.set(f'电极 {eid} 未切换：{reason}');self.log(self.open_loop_status_var.get());return False
            ok=self._apply_manual_electrode_changes({eid:1-current_state})
            if ok:
                d=self.layout_desk
                d.invalidate();d.generation+=1
                if d.window:d.window.rows.clear()
                d.last=d.last_packet=None
                self._open_loop_plan=None
                self.open_loop_status_var.set(f'电极 {eid} 已确认'+('关闭' if current_state else '开启')+'；其余保持')
                self._draw_matrix_canvas()
            return ok

        if additive:
            self._apply_manual_electrode_changes({eid: 0 if current_state else 1})
            return

        if current_state:
            self._apply_manual_electrode_changes({eid: 0})
            return

        active_neighbor_ids = {
            active_id
            for active_id in active_ids
            if cell_from_electrode_id(active_id, self.cols) in self._manual_neighbor_cells(cell)
        }
        changes = {active_id: 0 for active_id in active_neighbor_ids}
        changes[eid] = 1
        self._apply_manual_electrode_changes(changes)


    def _hardware_manual_control_blocked(self):
        if getattr(self, '_timed_mix_owned', False):
            self.log('定时四宫格占用电极，手动操作已忽略')
            return True
        if self._experiment_active:
            self.log("第二章实验运行中，手动电极控制已锁定")
            return True
        if self.is_simulation_mode():
            return False
        if self.hardware_state_uncertain:
            self.log("硬件状态未知，禁止手动操作；请重新连接并确认 ALL_OFF")
            return True
        if self.hardware_auto_owned:
            self.log("PC 自动控制仍占有电极；请先全部关闭以释放手动控制")
            return True
        return False

    def _clear_local_electrode_display(self):
        for info in self.buttons.values():
            info["state"] = 0
        self.active_auto_cells = set()
        self._set_active_count(0)
        self._draw_matrix_canvas()

    def _release_hardware_auto_ownership(self):
        if self.is_simulation_mode() or not self.hardware_auto_owned:
            return True
        if not self.is_connected or not self.electrode_transactions.all_off():
            self.hardware_state_uncertain = True
            self.log("自动任务结束时 ALL_OFF 未确认，硬件状态未知并保持手动锁定")
            return False
        self.hardware_state_uncertain = False
        self.hardware_auto_owned = False
        self._clear_local_electrode_display()
        self.log("自动任务结束：STM32 已确认 ALL_OFF，手动控制已释放")
        return True

    def reset_all(self):
        if getattr(self, '_timed_mix_owned', False):
            self._timed_mix_release_requested = True
            self.stop_timed_mixing()
            return
        if self._experiment_active:
            self.stop_experiment()
            return
        if self.auto_running:
            self.stop_auto_control("全部关闭")
        self.log("正在关闭所有电极...")

        if not self.is_simulation_mode() and self.is_connected:
            if not self.electrode_transactions.all_off():
                self.hardware_state_uncertain = True
                self.hardware_auto_owned = True
                self.log("紧急 ALL_OFF 未收到确认，硬件电极状态未知")
                self.auto_status_label.config(text="闭环: 硬件状态未知", fg=self.colors["danger"])
                return
            self.hardware_state_uncertain = False
            self.hardware_auto_owned = False
            self._open_loop_release_required = False

        self._clear_local_electrode_display()

        if self.is_simulation_mode():
            self.log("仿真后端 -> 全部电极关闭")
            self._render_sim_camera_frame()
            return
        if not self.is_connected:
            self.log("串口未连接，仅关闭本地显示")
            return
        self.log("STM32 已确认紧急 ALL_OFF")

    def update_ui_only(self, eid, state):
        if eid not in self.buttons:
            return
        old_state = self.buttons[eid]["state"]
        self.buttons[eid]["state"] = 1 if state else 0
        if old_state != self.buttons[eid]["state"]:
            delta = 1 if self.buttons[eid]["state"] == 1 else -1
            new_count = max(0, min(self.total_channels, self.active_channels + delta))
            self._set_active_count(new_count)
        self._draw_matrix_canvas()

    def receive_data(self):
        while not self.stop_event.is_set():
            if self.is_connected and self.ser:
                try:
                    if self.ser.in_waiting:
                        line = self.ser.readline().decode("utf-8", errors="ignore").strip()
                        if line:
                            if self.electrode_transactions.feed_line(line):
                                if line.startswith("ERR:"):
                                    self.root.after(0, self.log, f"STM32 协议错误 <- {line}")
                            elif line.startswith("SYNC:"):
                                # Capture before invalidation: Tk may finish the
                                # session concurrently after observing unknown.
                                shared_open_loop = self._shared_open_loop_manual()
                                if hasattr(self, 'electrode_event_stream'):
                                    self.electrode_event_stream.emit(dict(event='state_unknown',
                                        **clock_stamp(), line=line, error='external state sync requires resynchronization'))
                                parts = line.split(":")
                                if len(parts) == 3:
                                    try:
                                        p_id = int(parts[1])
                                        p_state = int(parts[2])
                                        if shared_open_loop:
                                            self.root.after(0, self.log, '开环收到外部SYNC：状态未知，保留最后APPLIED显示并停止后续请求')
                                        else:
                                            self.root.after(0, self.update_ui_only, p_id, p_state)
                                    except ValueError:
                                        self.root.after(0, self.log, f"同步数据格式错误: {line}")
                            else:
                                self.root.after(0, self.log, f"收到 <- {line}")
                except Exception as exc:
                    if hasattr(self, 'electrode_event_stream'):
                        self.electrode_event_stream.emit(dict(event='state_unknown',
                            **clock_stamp(), error=f'serial receive failed: {exc}'))
                    self.root.after(0, self.log, f"接收错误: {exc}")
                    time.sleep(1)
            time.sleep(0.01)

    def log(self, msg):
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.config(state="normal")
        self.log_text.insert(tk.END, f"[{timestamp}] {msg}\n")
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            self.log_text.delete("1.0", f"{min(LOG_TRIM_BATCH + 1, line_count)}.0")
        self.log_text.see(tk.END)
        self.log_text.config(state="disabled")

    def log_feedback(self, action, msg, key=None, interval_s=0.6, force=False):
        log_key = key or f"{action}:{msg}"
        now = time.monotonic()
        last = self.feedback_log_times.get(log_key, 0.0)
        if not force and now - last < interval_s:
            return
        self.feedback_log_times[log_key] = now
        self.log(f"修正反馈[{action}] {msg}")

    def on_close(self):
        if getattr(self, '_timed_mix_owned', False):
            self._timed_mix_release_requested = True
            self.stop_timed_mixing()
            if self._timed_mix_owned:
                self.root.after(50, self.on_close)
                return
        if self._open_loop_release_required:
            was_connected = self.is_connected
            if not self._release_open_loop_hardware() and was_connected:
                return
        if self._experiment_active:
            self._experiment_closing = True
            self.stop_experiment()
            return
        if self._stop_realtime_for_close():
            self.root.after(50,self.on_close)
            return
        source = getattr(self, '_hardware_camera_source', None)
        if source is not None and source.worker.is_alive():
            self.auto_running = False
            self.camera_running = False
            if hasattr(self, '_hardware_camera_stop'):
                self._hardware_camera_stop.set()
            source.close()
            if not getattr(self, '_camera_close_waiting', False):
                self._camera_close_waiting = True
                self.log('正在结束相机录像并保存时间/电极日志，请稍候')
            self.root.after(50, self.on_close)
            return
        self.stop_event.set()
        observer=getattr(self,'_letter_observer',None)
        if observer is not None:observer.shutdown()
        self.auto_running = False
        self.camera_running = False
        if hasattr(self, "_hardware_camera_stop"):
            self._hardware_camera_stop.set()
        if getattr(self, "_hardware_camera_source", None) is not None:
            self._hardware_camera_source.close()
        for after_id in (self.auto_after_id, self.camera_after_id, self.manual_after_id,
                         self.planning_poll_after_id, self.experiment_after_id, self.sash_after_id):
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except Exception:
                    pass
        if self.ser and self.ser.is_open:
            self.ser.close()
        if self.camera_thread:
            self.camera_thread.join(timeout=1)
        self.root.destroy()

    def _apply_manual_electrode_changes(self, changes, log_send=True):
        if self._shared_open_loop_manual():
            return self._queue_open_loop_manual(changes)
        effective_changes = {
            int(eid): 1 if state else 0
            for eid, state in changes.items()
            if eid in self.buttons and self.buttons[eid]["state"] != (1 if state else 0)
        }
        if not effective_changes:
            return True
        if self._hardware_manual_control_blocked():
            return False

        if not self.is_simulation_mode():
            if not self.is_connected:
                if log_send:
                    self.log("串口未连接，手动电极未发送")
                return False

            result = self.electrode_transactions.apply_changes(effective_changes)
            if not result.applied:
                self.hardware_state_uncertain = True
                self.auto_status_label.config(text="闭环: 手动通信失败，硬件状态未知", fg=self.colors["danger"])
                self.log(f"手动事务 {result.sequence} 未确认生效：{result.error}，禁止继续手动操作")
                return False

            for changed_id, changed_state in sorted(effective_changes.items()):
                self.update_ui_only(changed_id, changed_state)
            if log_send:
                self.log(f"手动事务 {result.sequence} 已生效，变化 {len(effective_changes)} 个电极")
            return True

        for changed_id, changed_state in sorted(effective_changes.items()):
            self.update_ui_only(changed_id, changed_state)
            self.send_command(HardwareProtocol.set_electrode(changed_id, changed_state), log_send=log_send)
        return True
