"""Operator-confirmed restart in the same bench recipe. No serial operations here."""
import json
import tkinter as tk
from tkinter import simpledialog, ttk, messagebox

from .zju_global import CheckpointHold, DISPENSE_RULE, HOLD_ONLY, OVERLAP_HOLD_S


def previous_run(root, plan, simulation):
    for path in sorted(root.glob('*/manifest.json'), reverse=True):
        record=json.loads(path.read_text(encoding='utf8'))
        if record.get('simulation') is not simulation or record.get('control_mode')!='manual_global_open_loop':
            continue
        settings=record.get('settings',{})
        if settings.get('pattern')=='CSE':continue
        if settings.get('pattern')=='ZJU' and record.get('routes')!={d:list(r) for d,r in plan.routes.items()}:
            continue  # A separately planned live-pool session is not this frozen recipe.
        if (record.get('routes')!={d:list(r) for d,r in plan.routes.items()}
                or settings.get('dispense_rule')!=DISPENSE_RULE
                or settings.get('always_on_outlets')!=sorted(HOLD_ONLY)
                or settings.get('overlap_hold_after_ack_s')!=OVERLAP_HOLD_S):
            raise ValueError('上次 ZJU 会话的路径或出液规则不同，不能按相同拍号续做')
        return path.parent.name
    if not simulation:
        raise ValueError('未找到这台机器的原实物 ZJU 会话，无法核对路线')
    return '控制预演'


def choose_checkpoint(parent, plan, baseline, source):
    choices={}
    for phase in range(1,plan.length-1):
        for stretched in ((True,False) if plan.finishing_at(phase) else (False,)):
            label=f'第 {phase} 拍 · '+('拉伸中，未收尾' if stretched else '已完成')
            choices[label]=CheckpointHold.from_plan(plan,phase,stretched)

    class Picker(simpledialog.Dialog):
        def buttonbox(self):
            row=ttk.Frame(self)
            row.pack(pady=6)
            ttk.Button(row,text='确认续做',command=self.ok).pack(side='left',padx=5)
            ttk.Button(row,text='取消',command=self.cancel).pack(side='left',padx=5)
            self.bind('<Escape>',self.cancel)

        def body(self, master):
            ttk.Label(master,text=f'原会话：{source}').pack(anchor='w')
            ttk.Label(master,text='选择芯片现在所在的拍和阶段，不是你想走的下一拍。').pack(anchor='w')
            combo=self.combo=ttk.Combobox(master,values=list(choices),state='readonly',width=35)
            combo.pack(anchor='w',pady=5)
            self.detail=tk.StringVar(master)
            ttk.Label(master,textvariable=self.detail,wraplength=530,justify='left').pack(anchor='w')
            self.checked=tk.BooleanVar(master)
            ttk.Checkbutton(master,text='我已核对当前实物的液滴位置、出口、拖尾及故障区，可以保持这一拍',
                            variable=self.checked).pack(anchor='w',pady=6)
            def show(_=None):
                self.checked.set(False)
                c=choices.get(combo.get())
                if c is None:
                    self.detail.set('尚未选择；软件不会根据旧照片认定当前状态。')
                    return
                desc=('保持现有电极，不发命令。' if baseline else
                      f'当前回执为全关；确定后仅建立本阶段的 {len(c.active)} 个保持电极。')
                try:c.validate_baseline(baseline)
                except ValueError as exc:desc=str(exc)
                cells='、'.join(f'{d}:{i}' for d,i in plan.positions_at(c.phase).items())
                follow=(f'下一次单步仅关闭 {sorted(c.active-plan.active_at(c.phase))}，不进下一拍。'
                        if c.stretched else f'下次单步才执行第 {c.phase+1} 拍。')
                self.detail.set(f'计划位置：{cells}\n\n{desc}\n{follow}')
            matches=[label for label,c in choices.items() if c.active==baseline]
            if len(matches)==1:combo.set(matches[0])
            combo.bind('<<ComboboxSelected>>',show)
            show()
            return combo

        def validate(self):
            c=choices.get(self.combo.get())
            if c is None or not self.checked.get():
                messagebox.showwarning('未确认','请先选拍并核对位置；无法确认请取消。',parent=self)
                return False
            try:c.validate_baseline(baseline)
            except ValueError as exc:
                messagebox.showwarning('不能续做',str(exc),parent=self)
                return False
            return True

        def apply(self):
            c=choices[self.combo.get()]
            self.result=(c.phase,c.stretched)

    return Picker(parent,title='从已有拍续做').result
