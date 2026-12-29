"""Operator-only, non-modal controls. This module never opens a serial port."""
from __future__ import annotations

import re
import time
import tkinter as tk
from tkinter import ttk

from .dual_power import FAULTS, PROFILE, RESULTS, STATES, Setpoint
from .p1_link import P1Error


class PowerPanel:
    def __init__(self, app, card, row):
        self.app = app
        self._confirming = None
        self._painted = None
        self._last_state = None
        self._session = None
        c = app.colors
        font = (app.font_family, 9)
        bold = (*font, "bold")
        self.bus = tk.StringVar(card)
        self.ito = tk.StringVar(card, "—")
        self.hz = tk.StringVar(card, "300")
        self.summary = tk.StringVar(card)
        self.reason = tk.StringVar(card)
        self.status = tk.Label(row, bg=c["panel"], fg=c["text"], font=bold, anchor="w",
                               textvariable=self.summary)
        self.status.pack(side="left", fill="x", expand=True, padx=(14, 4))
        panel = tk.Frame(card, bg=c["panel_alt"])
        panel.pack(fill="x")
        self.edit = tk.Frame(panel, bg=c["panel_alt"])
        self.edit.pack(side="left", fill="x", expand=True, padx=9, pady=4)

        def label(text, **values):
            w = tk.Label(self.edit, text=text, bg=c["panel_alt"], fg=c["text"], font=font, **values)
            w.pack(side="left", padx=(4, 4))
            return w

        label("主母线")
        self.main_entry = ttk.Entry(self.edit, width=5, justify="center", textvariable=self.bus)
        self.main_entry.pack(side="left")
        label("V    ITO 顶板")
        label("", textvariable=self.ito, width=4)
        label("V    激励")
        self.hz_entry = ttk.Entry(self.edit, width=5, justify="center", textvariable=self.hz)
        self.hz_entry.pack(side="left")
        label("Hz")
        self.action = app._make_button(self.edit, "开启双路", self.review, c["accent"], "white")
        self.action.pack(side="left", padx=(8, 6))
        self.reset = app._make_button(self.edit, "清除故障", self.clear_fault, c["btn_off"], c["text"])
        self.reset.pack(side="left", padx=(0, 8))
        self.message = tk.Label(self.edit, textvariable=self.reason, anchor="w", bg=c["panel_alt"],
                                fg=c["muted"], font=font)
        self.message.pack(side="left", fill="x", expand=True)
        # Replace the edit line in place. Readback and ALL_OFF remain visible.
        self.check = tk.Frame(panel, bg=c["panel_alt"])
        self.confirm = app._make_button(self.check, "确认开启", self.submit, c["accent"], "white")
        self.confirm.pack(side="right", padx=(8, 0))
        self.cancel = app._make_button(self.check, "取消", self.dismiss, c["btn_off"], c["text"])
        self.cancel.pack(side="right")
        self.question = tk.Label(self.check, anchor="w", fg=c["text"], bg=c["panel_alt"], font=bold)
        self.question.pack(side="left", fill="x", expand=True)
        for field in (self.bus, self.hz):
            field.trace_add("write", self._edited)
        self.refresh()

    def _edited(self, *_):
        self.dismiss()
        self.refresh()

    def target(self):
        a, b = self.bus.get().strip(), self.hz.get().strip()
        if not re.fullmatch("[1-9][0-9]{1,2}", a) or not re.fullmatch("[1-9][0-9]{2,3}", b):
            raise ValueError("主母线 40–360 V，填偶数。激励 100–1000 Hz")
        return Setpoint(int(a), int(b))

    def dismiss(self):
        self._confirming = None
        self.confirm.configure(state="disabled")
        self.check.pack_forget()
        if not self.edit.winfo_manager():
            self.edit.pack(side="left", fill="x", expand=True, padx=9, pady=4)

    def _blocked(self):
        a = self.app
        return (a.hardware_state_uncertain or a.auto_running or a.active_channels or
                a._timed_mix_owned or a._experiment_active or a._open_loop_release_required)

    def review(self):
        link = self.app.ser
        try:
            target = self.target()
            s = getattr(link, "power", None)
            if not s or self._blocked() or link.power_busy:
                return
            op = "TUNE" if s.state == "RUN" else "START"
            s.can_request(op, s.revision, target)
        except (P1Error, ValueError) as exc:
            self.app.log(str(exc))
            return
        self._confirming = (link, op, s.revision, target, time.monotonic() + 20)
        if getattr(self.app, "offline_practice", False):
            label = "本次仅在电脑内模拟，不向任何设备发送指令。"
        elif op == "START":
            label = "须先核验参考、保护和隔离。两路稳定后启用半桥。"
        else:
            label = "将暂停半桥，两路稳定后恢复激励。"
        self.question.config(text=f"主母线 {target.bus} V   ITO {target.ito_v} V   {target.hz} Hz      {label}")
        self.edit.pack_forget()
        self.check.pack(side="left", fill="x", expand=True, padx=9, pady=4)
        self.confirm.config(text="确认开启" if op == "START" else "确认调压", state="normal")
        self.cancel.focus_set()

    def submit(self):
        info = self._confirming
        self.dismiss()
        if info:
            link, op, rev, target, expiry = info
            try:
                if (time.monotonic() >= expiry or link is not self.app.ser or
                        self._blocked() or target != self.target()):
                    raise P1Error("条件变化，已取消高压请求")
                link.request_power(op, rev, target)
            except (P1Error, ValueError) as exc:
                self.app.log(f"未提交高压请求。{exc}")
        self.refresh()

    def clear_fault(self):
        link = self.app.ser
        s = getattr(link, "power", None)
        if s and s.state == "FAULT":
            try:
                link.request_power("RESET", s.revision)
            except P1Error as exc:
                self.app.log(f"未能清除故障。{exc}")
        self.refresh()

    def observe(self, event):
        """Runs on Tk. Never turn a stale event into an authorization."""
        if event["event"] != "power_status":
            return
        if event["result"] != "OK":
            self.app.log("背板拒绝操作，" + RESULTS[event["result"]])
        new = (event["state"], event["fault"])
        if new == self._last_state:
            return
        self._last_state = new
        state, fault = new
        if fault:
            self.app.log("双路停机，" + FAULTS[fault] + "。清除故障不会重新启动。")
        elif state != "OFF":
            self.app.log(f"{STATES[state]}。主母线目标 {event['bus']} V，"
                         f"顶板目标 {event['ito_target_v']} V，激励 {event['hz']} Hz。")
        else:
            self.app.log("背板报告高压请求已关。回读不能作为已放电的证明。")

    def refresh(self):
        a = self.app
        link = a.ser
        if link is not self._session:
            self.dismiss()
            self._session = link
            self._last_state = None
            self._painted = None
        profile = getattr(link, "profile", "")
        s = getattr(link, "power", None)
        busy = bool(getattr(link, "power_busy", False))
        blocked = self._blocked()
        if self._confirming:
            _, _, rev, _, end = self._confirming
            if not s or s.revision != rev or busy or blocked or time.monotonic() >= end:
                self.dismiss()
        key = (s, busy, blocked, self.bus.get(), self.hz.get(), a.hardware_state_uncertain)
        if self._painted == key:
            return
        self._painted = key
        try:
            target = self.target()
            issue = ""
        except ValueError as exc:
            target, issue = None, str(exc)
        self.ito.set(str(target.ito_v) if target else "—")
        enabled = reset = False
        changing = bool(s and s.state == "RUN")
        color = a.colors["text"]
        if not link:
            summary = "高压状态未知" if a.hardware_state_uncertain else "双路高压未连接"
            reason = "仅 P2H1 支持联动控制，开机默认关闭"
        elif profile != PROFILE:
            summary, reason = "监测版 · 高压请求锁定", "当前为 P1M1，仅支持阵列与数字状态监测"
        elif not s:
            summary, reason = "等待双路回读", "尚未确认电压或关断状态"
        else:
            volts = f"母线 {s.main_mv/1000:.1f} V    ITO {s.ito_mv/1000:.1f} V" if s.valid else "电压回读无效"
            state = FAULTS[s.fault] if s.fault else STATES[s.state]
            hb = "半桥已请求" if s.bridge else "半桥禁用"
            summary = f"{state}    {volts}    {hb}"
            if s.fault or not s.valid or s.energized:
                color = a.colors["danger"]
            if busy:
                reason = "等待背板确认"
            elif not s.valid:
                reason = "参考或 ADC 异常，调压已锁定"
            elif s.pins != 7:
                reason = "低压或过压许可缺失"
            elif s.fault:
                reset = s.ready and s.fault != 8 and s.clear and not blocked
                reason = "复位后保持关断" if reset else "故障未解除，禁止启动"
            elif s.state in ("RAMP", "TUNE"):
                reason = f"等待 {s.bus} V / {s.bus//2} V 稳定"
            elif blocked or not s.clear:
                reason = "调压前需结束任务并清空选通"
            elif not changing and not s.ready:
                reason = "等待电压回落和参考稳定"
            elif issue:
                reason = issue
            elif changing and target.hz != s.hz:
                reason = "修改频率前先关闭双路"
            elif changing:
                reason = f"当前目标 {s.bus} V / {s.bus//2} V  ·  {s.hz} Hz"
                enabled = target.bus != s.bus
            else:
                enabled = True
                reason = "2∶1 联动，达标后启用半桥"
        self.summary.set(summary)
        self.status.config(fg=color)
        self.reason.set(reason)
        self.action.config(text="联动调压" if changing else "开启双路",
                           bg=a.colors["accent"] if enabled else a.colors["btn_off"],
                           disabledforeground=a.colors["muted"],
                           state="normal" if enabled else "disabled")
        self.hz_entry.config(state="disabled" if s and s.energized else "normal")
        self.reset.config(state="normal" if reset else "disabled")
