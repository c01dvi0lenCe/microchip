"""Real operator pages; no simulated observations or implicit actuation."""
from collections import deque
import tkinter as tk
from tkinter import ttk

from dmf.layout import electrode_id, is_core_cell, cell_from_electrode_id
from .status_display import StatusDisplay
from .open_loop_sequence import four_cell_choices

LAYOUT_TASK='视觉路径规划'
ROUTE_TASKS=('规划移动路径','多组四宫格')
TASK_LABELS={ROUTE_TASKS[0]:'开环路径规划',ROUTE_TASKS[1]:ROUTE_TASKS[1],LAYOUT_TASK:LAYOUT_TASK}

class OperatorProfileMixin:
    def _layout_editor_selected(self):
        return getattr(self,'_planning_task',None)==LAYOUT_TASK

    def _select_planning_task(self,_event=None):
        from .bench_layout_plan import KIND
        desk=self.layout_desk
        label=self.planning_task_var.get()
        name=next((kind for kind,v in TASK_LABELS.items() if v==label),label)
        if (name not in (LAYOUT_TASK,*ROUTE_TASKS) or self._timed_mix_owned or self.auto_running or self.hardware_auto_owned
                or self._experiment_active or desk.shadow_active or desk.job or desk.collector):
            self.planning_task_var.set(TASK_LABELS[self._planning_task])
            self.open_loop_status_var.set('当前任务或空背景采集未结束，不能切换规划任务')
            return False
        if name==self._planning_task:return True
        desk.invalidate()
        self.open_loop_kind_var.set(KIND if name==LAYOUT_TASK else name)
        self.on_open_loop_kind_changed()
        desk.tab()
        return True

    def _show_planning_task(self,kind):
        self.planning_manual_var.set(False)
        self._planning_task=kind if kind in ROUTE_TASKS else LAYOUT_TASK
        self.planning_task_var.set(TASK_LABELS[self._planning_task])
        if self._layout_editor_selected():
            self._route_box.pack_forget();self._layout_box.pack(fill='x')
        else:
            self._layout_box.pack_forget();self._route_box.pack(fill='x')

    def _operator_route_action(self,command):
        self.planning_manual_var.set(False)
        if self._planning_task not in ROUTE_TASKS or self.open_loop_kind_var.get()!=self._planning_task:return False
        if self._timed_mix_owned and (self._timed_mix_kind!='open_loop' or self._open_loop_running_kind!=self._planning_task):return False
        if command==self.start_open_loop:
            return False if self._timed_mix_owned else command(manual=False)
        if command==self.step_open_loop:
            if not self._timed_mix_owned:return self.start_open_loop(manual=True)
            if not self._timed_mix.manual:return False
        return command()

    def _build_operator_visual_controls(self, parent):
        from .bench_layout_desk import LayoutDesk
        self._planning_task=LAYOUT_TASK
        self._ring_draft=[]
        self._route_history=deque(maxlen=self.max_undo_snapshots)
        self._route_pairs=[]
        self.planning_task_var=tk.StringVar(parent,value=LAYOUT_TASK)
        toolbar=ttk.Frame(parent);toolbar.pack(fill='x',padx=6,pady=(0,3))
        ttk.Label(toolbar,text='规划任务').pack(side='left')
        editor=ttk.Frame(parent);editor.pack(fill='x')
        self._route_box=ttk.Frame(editor)
        self._build_open_loop_controls(self._route_box,selector_parent=toolbar)
        self.planning_manual_var=tk.BooleanVar(parent,False)
        self.planning_manual_btn=ttk.Checkbutton(toolbar,text='电极开关',variable=self.planning_manual_var,
                                                 command=self._select_idle_switch)
        self.planning_manual_btn.pack(side='left',padx=(8,2))
        self.open_loop_controls_frame.config(text='路径执行')
        self.route_pick_row=ttk.Frame(self.route_commands)
        ttk.Label(self.route_pick_row,text='画布选点').pack(side='left')
        for role in ('起点','终点','障碍'):
            ttk.Radiobutton(self.route_pick_row,text=role,variable=self.open_loop_pick_var,value=role,
                            command=lambda:self.planning_manual_var.set(False)).pack(side='left')
        self.route_clear_btn=ttk.Button(self.route_pick_row,text='清除',width=6,command=self._clear_route_layout)
        self.route_clear_btn.pack(side='left',padx=6)
        self.ring_row=ttk.Frame(self.route_commands)
        ttk.Button(self.ring_row,text='撤销末组',command=self._undo_ring).pack(side='left')
        self.ring_info=self.route_info
        self._layout_box=letters=ttk.Frame(editor)
        letters.pack(fill='x')
        self.layout_desk=LayoutDesk(self,letters)
        row=ttk.Frame(letters);row.pack(fill='x')
        for label,action in [('开始执行','start'),('步进','step'),('暂停','pause'),('停止','stop')]:
            btn=ttk.Button(row,text=label,width=13 if action=='start' else 8,command=lambda op=action:self._bench_letter_action(op))
            btn.pack(side='left',padx=2)
            if action=='start':self.layout_desk.start_btn=btn
            if action=='pause':self.bench_pause_btn=btn
            if action=='step':self.bench_step_btn=btn
        self.zju_manual_confirm_btn=ttk.Button(row,text='人工确认本拍',command=self.zju_manual_confirm)
        self.open_loop_step_btn=self.bench_step_btn
        self.open_loop_pause_btn=self.bench_pause_btn
        self.layout_desk.sync_actions()
        for var in (self.open_loop_status_var,self.open_loop_live_status_var):
            StatusDisplay(letters,var,lines=1,bg=self.colors['panel'],fg=self.colors['text']).pack(fill='x')
        frame=tk.LabelFrame(parent,text='真实视觉反馈任务',bg=self.colors['panel'])
        # Legacy automatic research tasks are separate from the operator's layout executor.
        self.visual_status_var=tk.StringVar(value='未就绪：模型适配、本次装夹配准、真实到达核对及无输出联调尚待验收')
        self.auto_status_label=tk.Label(frame,textvariable=self.visual_status_var,
            bg=self.colors['panel'],fg=self.colors['muted'],wraplength=710,justify='left')
        self.auto_status_label.pack(fill='x',padx=8,pady=6)
        self.visual_start_button=tk.Button(frame,text='启动视觉闭环',state='disabled')
        self.visual_start_button.pack(anchor='w',padx=8,pady=(0,6))
        tk.Label(frame,text='预览和录像不控制电极；视觉执行请使用路径规划页。',
            bg=self.colors['panel'],fg=self.colors['text']).pack(anchor='w',padx=8,pady=(0,5))

    def _bench_letter_action(self,action):
        self.planning_manual_var.set(False)
        if not self._layout_editor_selected():return False
        desk=self.layout_desk
        if desk.shadow_active:
            if action=='start':return desk.start()
            if action=='stop':desk.invalidate();self.open_loop_status_var.set('已停止只读核对')
            elif action=='pause':desk.pause_shadow()
            return
        if self._timed_mix_owned:
            if not desk.owns_task():
                self.open_loop_status_var.set('其他任务正在运行，实物规划未接管');return False
            if action=='start':return desk.start()
            command={'step':desk.step,'pause':self.pause_resume_open_loop,'stop':self.stop_timed_mixing}.get(action)
            return command() if command else False
        if self.auto_running or self._experiment_active or self.hardware_auto_owned:return False
        if action=='start':return desk.start()
        if action=='step':return desk.step()
        self.open_loop_status_var.set('当前没有正在执行的实物规划');return False

    def _route_edit_locked(self):
        return self._timed_mix_owned or self.auto_running or self.hardware_auto_owned or self._experiment_active

    def _idle_switch_blocked(self):
        d=self.layout_desk
        return self._route_edit_locked() or d.shadow_active or d.collector is not None or d.job is not None

    def _select_idle_switch(self):
        if self._idle_switch_blocked():
            self.planning_manual_var.set(False)
            self.open_loop_status_var.set('当前任务占用，不能切换到空闲电极开关')
        elif self.planning_manual_var.get():
            self.open_loop_status_var.set('电极开关：点击只切换该电极，其他导通保持')
        else:self.open_loop_status_var.set('已返回规划选点；电极状态保持')

    def _remember_route_layout(self):
        self._route_history.append((tuple(self._route_pairs),frozenset(self.obstacle_cells),
                                    self._open_loop_plan is not None))

    def _route_summary(self):
        def label(value):return '待选' if value is None else str(electrode_id(*value))
        pairs=[f'D{k}：{label(s)} → {label(t)}' for k,(s,t) in enumerate(self._route_pairs,1) if s is not None or t is not None]
        return f'任务 {len(pairs)} · 障碍 {len(self.obstacle_cells)}\n'+('　'.join(pairs) or '尚未选点')

    def _route_layout_changed(self, action=''):
        self.path=[];self._open_loop_plan=None;self._open_loop_preview=True
        self.start_cell,self.goal_cell=next((p for p in self._route_pairs if p!=(None,None)),(None,None))
        self.route_info.set(self._route_summary())
        self.open_loop_status_var.set(action or '布局已更新，尚未预检')
        self._draw_matrix_canvas()

    def _clear_route_layout(self):
        self.planning_manual_var.set(False)
        if self._planning_task!=ROUTE_TASKS[0] or self._route_edit_locked():return
        if not self._route_pairs and not self.obstacle_cells:return
        self._remember_route_layout()
        self._route_pairs.clear()
        self.obstacle_cells.clear()
        self._route_layout_changed('已清除开环布局')

    def _undo_route_layout(self):
        self.planning_manual_var.set(False)
        if self._route_edit_locked():return
        if not self._route_history:
            self.open_loop_status_var.set('没有可撤销的开环布局编辑');return
        pairs,obstacles,was_checked=self._route_history.pop()
        self._route_pairs=list(pairs)
        self.obstacle_cells=set(obstacles)
        self._route_layout_changed('已撤销上一步编辑')
        # Rebuild a prior preview against today's faults and acknowledged state.
        if was_checked:self.precheck_open_loop()

    def _operator_pick_cell(self, cell):
        if self._route_edit_locked():
            self.log('任务运行中，不接受选点修改');return
        if self._planning_task not in ROUTE_TASKS or self.open_loop_kind_var.get()!=self._planning_task:return
        if not is_core_cell(cell):
            self.open_loop_status_var.set('移动路径起终点请选择核心1–400电极');return
        if self.open_loop_kind_var.get()=='多组四宫格':
            self._pick_ring_endpoint(electrode_id(*cell));return
        role=self.open_loop_pick_var.get()
        if role=='障碍':
            if any(cell in pair for pair in self._route_pairs):
                self.open_loop_status_var.set('不能把已选起终点设为障碍');return
            self._remember_route_layout()
            self.obstacle_cells.symmetric_difference_update({cell})
        elif role not in ('起点','终点') or cell in self.obstacle_cells or electrode_id(*cell) in self.hardware_reminder_ids:
            self.open_loop_status_var.set('起终点不能在障碍或故障保护区');return
        else:
            j=0 if role=='起点' else 1
            k=next((n for n,p in enumerate(self._route_pairs) if p[j]==cell),None)
            remove=k is not None
            if not remove:
                k=next((n for n,p in enumerate(self._route_pairs) if p[j] is None),len(self._route_pairs))
                if k>=50:
                    self.open_loop_status_var.set('最多 50 滴');return
            self._remember_route_layout()
            if k==len(self._route_pairs):self._route_pairs.append((None,None))
            s,t=self._route_pairs[k];v=None if remove else cell
            self._route_pairs[k]=(s,v) if j else (v,t)
            while self._route_pairs and self._route_pairs[-1]==(None,None):self._route_pairs.pop()
        self.path_canvas.focus_set()
        self._route_layout_changed()

    def _undo_ring(self):
        if self._timed_mix_owned:return
        if self._ring_draft:self._ring_draft.clear()
        elif self.open_loop_groups:
            self.open_loop_groups.pop();self._open_loop_selected=None
        self._open_loop_plan=None;self._refresh_open_loop_groups()
        self.ring_info.set(f'已有 {len(self.open_loop_groups)} 条路线 · 请点起点，再点终点')

    def _pick_ring_endpoint(self,eid):
        if eid in self.hardware_reminder_ids:
            self.open_loop_status_var.set('不能选择故障或保护电极');return
        draft=self._ring_draft
        if not draft:
            draft.append(eid);self.ring_info.set(f'起点 {eid} · 请点同一四宫格内的终点')
        else:
            end=draft[1] if len(draft)>1 else eid
            options=[r for r in four_cell_choices(draft[0],end) if not set(r)&self.hardware_reminder_ids
                     and all(i in r for i in draft[2:]) and eid in r]
            if not options:
                self.ring_info.set('不构成可用四宫格，请重新点选或撤销');return
            if len(options)>1:
                draft.append(eid)
                self.ring_info.set(f'{draft[0]} → {end} · 请再点所需四宫格的一角以确定范围')
            else:
                gid=f'G{self._open_loop_next_id}';self._open_loop_next_id+=1
                self.open_loop_groups.append(dict(group_id=gid,start=draft[0],target=end,ring=list(options[0])))
                self._open_loop_selected=gid;draft.clear()
                self.ring_info.set(f'{gid} 已选 · 可继续点下一对起终点')
        self._open_loop_plan=None;self._open_loop_preview=True;self._refresh_open_loop_groups()

    def _draw_operator_command_overlay(self, manual):
        for cell in self._active_cells():self._draw_cell(cell,fill=self.colors['btn_on'],outline='')
        self._draw_hardware_reminders()
        marked = set()
        if manual:
            if hasattr(self, 'pair_controls'):
                marked = self.pair_controls.draw()
            self._draw_manual_electrode_ids(marked)
        elif self._layout_editor_selected():
            if self._open_loop_view_active() and getattr(self._open_loop_plan,'run_outlets',None) is not None:
                self._draw_open_loop_overlay()
            self.layout_desk.draw()
        else:
            if getattr(self,'_planning_task',None)==ROUTE_TASKS[0]:
                for c in self.obstacle_cells:self._draw_cell(c,fill='#7a8085',outline='#373e43')
            elif getattr(self,'_ring_draft',None):
                for i in self._ring_draft:self._draw_cell(cell_from_electrode_id(i),fill='',outline=self.colors['target_edge'],width=3)
            if self._open_loop_view_active():self._draw_open_loop_overlay()
            if self.open_loop_kind_var.get()=='规划移动路径':
                for k,pair in enumerate(self._route_pairs,1):
                    for c,color in zip(pair,(self.colors['droplet_a'],self.colors['target_edge'])):
                        if c is not None:
                            self._draw_cell(c,fill='',outline=color,width=3)
                            if self._open_loop_plan is None:self._draw_cell_text(c,f'D{k}',fill=color)
        self._draw_open_loop_pending()
        self._draw_hardware_reminders(outline_only=True)
        if self.hover_cell is not None and electrode_id(*self.hover_cell) not in marked:
            self._draw_cell(self.hover_cell, fill='', outline='#1F2A33', width=2)
