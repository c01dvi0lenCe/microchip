"""Operator-drawn command routes. Camera preview is independent, never a gate."""
from pathlib import Path
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

from dmf.layout import cell_from_electrode_id, electrode_id, is_core_cell
from .open_loop_sequence import (FourCellTask, StartupClear, TimedPlanSequence, compile_four_cell_tasks, compile_picked_routes,
                                 compile_routes, four_cell_missing_fields)
from .open_loop_journal import OpenLoopJournal
from .zju_refill import Refill
from .zju_checkpoint import choose_checkpoint, previous_run
from .zju_global import CheckpointHold, DISPENSE_RULE
from .cse_simulation import BENCH_KINDS,OFFSETS
from .bench_layout_plan import KIND as LAYOUT_KIND, CUSTOM
from .status_display import StatusDisplay
from collections import Counter
from .zju_global import (BENCH_LIMITS, ResumeHold, DispenseCommand, GlobalPlan, KIND as ZJU, POOLS,
                         OVERLAP_HOLD_S, THROATS, HOLD_ONLY, TARGET_OFFSET, ZjuSequence, load_plan as load_zju)


class OpenLoopControllerMixin:
    def _init_open_loop(self):
        self.open_loop_kind_var=tk.StringVar(value=LAYOUT_KIND if self._operator_only else '规划移动路径')
        self.open_loop_pick_var=tk.StringVar(value='起点')
        self.open_loop_advance_var=tk.StringVar(value='定时')
        self.open_loop_dwell_var=tk.DoubleVar(value=1.)
        self.open_loop_cycles_var=tk.IntVar(value=2)
        self.open_loop_status_var=tk.StringVar(value='请先核对现场位置并规划；规划不通电' if self._operator_only
                                              else '定时开环：仅按命令与停留推进，不判定液滴到达')
        self.open_loop_live_status_var=tk.StringVar(value='')
        self.open_loop_groups=[]
        self._open_loop_next_id=1
        self._open_loop_selected=None
        self._open_loop_plan=None
        self._open_loop_preview=False
        self._open_loop_journal=None
        self._open_loop_output_dir=None
        self._open_loop_release_required=False
        self._open_loop_hidden_rows={}
        self.open_loop_output_root=Path(__file__).resolve().parents[1]/'results/hardware_open_loop'

    def _build_open_loop_controls(self,parent,*,selector_parent=None):
        frame=tk.LabelFrame(parent,text='路径定时开环（实物／控制预演；不使用视觉判定）',bg=self.colors['panel'])
        self.open_loop_controls_frame=frame
        frame.pack(fill='x',padx=6,pady=(0,4))
        commands=info=frame
        if self._operator_only:
            self.route_commands=commands=tk.Frame(frame,bg=self.colors['panel']);commands.pack(side='left',anchor='nw')
            info=tk.Frame(frame,bg=self.colors['panel']);info.pack(side='left',fill='both',expand=True,padx=(10,3))
            self.route_info=tk.StringVar(frame)
            StatusDisplay(info,self.route_info,lines=2,bg=self.colors['panel'],fg=self.colors['text']).pack(fill='x')
        row=tk.Frame(commands,bg=self.colors['panel']);row.pack(fill='x')
        choices=('规划移动路径','多组四宫格')
        if self._operator_only:
            from .operator_profile import LAYOUT_TASK,ROUTE_TASKS,TASK_LABELS
            names=tuple(TASK_LABELS[k] for k in (LAYOUT_TASK,*ROUTE_TASKS))
        else:names=(*choices,ZJU)
        kind=ttk.Combobox(selector_parent if selector_parent is not None else row,
            textvariable=self.planning_task_var if self._operator_only else self.open_loop_kind_var,
            state='readonly',values=names,width=13)
        self.open_loop_kind_combo=kind
        kind.pack(side='left',padx=3)
        kind.bind('<<ComboboxSelected>>',self._select_planning_task if self._operator_only else self.on_open_loop_kind_changed)
        self.open_loop_advance_combo=ttk.Combobox(row,textvariable=self.open_loop_advance_var,state='readonly',
            values=('定时','人工单步'),width=9)
        if not self._operator_only:self.open_loop_advance_combo.pack(side='left',padx=3)
        self.cse_plan_btn=ttk.Button(row,text='CSE 视觉规划',command=lambda:self._watch_letter(True))
        if not self._operator_only:self.cse_plan_btn.pack(side='right',padx=3)
        for label,var,low,high in [('停留/s',self.open_loop_dwell_var,.1,60),('圈数',self.open_loop_cycles_var,1,9999)]:
            field=tk.Frame(row,bg=self.colors['panel'])
            if label=='圈数' and self._operator_only:self.route_cycles_field=field
            else:field.pack(side='left')
            tk.Label(field,text=label,bg=self.colors['panel']).pack(side='left',padx=(5,2))
            tk.Spinbox(field,textvariable=var,from_=low,to=high,increment=.1 if low==.1 else 1,width=5).pack(side='left')
        actions=tk.Frame(commands,bg=self.colors['panel']);actions.pack(fill='x',pady=2)
        for text,command in [('预检',self.precheck_open_loop),('开始开环',self.start_open_loop),
                ('单步',self.step_open_loop),('暂停/继续',self.pause_resume_open_loop),('停止',self.stop_timed_mixing)]:
            dispatch=(lambda fn=command:self._operator_route_action(fn)) if self._operator_only else command
            label={'开始开环':'开始执行','单步':'步进'}.get(text,text) if self._operator_only else text
            btn=tk.Button(actions,text=label,command=dispatch);btn.pack(side='left',padx=3)
            if text=='暂停/继续':self.open_loop_pause_btn=btn
            if text=='单步':self.open_loop_step_btn=btn
            if text=='开始开环':self.open_loop_start_btn=btn
        self.manual_step_btn=self.open_loop_step_btn
        self.manual_pause_btn=self.open_loop_pause_btn
        if self._operator_only:
            self.open_loop_advance_var.trace_add('write',lambda *_:self._sync_route_actions())
            self._sync_route_actions()
        from .zju_review import start_snapshot
        self.zju_review_btn=tk.Button(actions,text='留存本拍图',command=lambda:start_snapshot(self))
        self.zju_checkpoint_btn=tk.Button(actions,text='从已有拍续做',command=self.resume_zju_checkpoint)
        if not self._operator_only:
            self.zju_manual_confirm_btn=tk.Button(actions,text='人工确认并走一拍',command=self.zju_manual_confirm)
        status_vars=[(self.open_loop_status_var,'muted')]
        if not self._operator_only:status_vars.append((self.open_loop_live_status_var,'text'))
        for var,color in status_vars:
            StatusDisplay(info,var,lines=2 if self._operator_only else 1,bg=self.colors['panel'],fg=self.colors[color]).pack(fill='x',padx=3)
        self.open_loop_editor=tk.Frame(frame,bg=self.colors['panel'])
        toolbar=tk.Frame(self.open_loop_editor,bg=self.colors['panel']);toolbar.pack(fill='x')
        for text,command in [('添加组',self.open_loop_add_group),('删除组',self.open_loop_delete_group),
                ('清选四点',self.open_loop_clear_ring),('清空组',self.open_loop_clear_groups)]:
            tk.Button(toolbar,text=text,command=command).pack(side='left',padx=3)
        tk.Label(toolbar,text='画布选点',bg=self.colors['panel']).pack(side='left',padx=(8,2))
        self.open_loop_group_pick_combo=ttk.Combobox(toolbar,textvariable=self.open_loop_pick_var,state='readonly',
            values=('起点','四点','终点'),width=6)
        self.open_loop_group_pick_combo.pack(side='left')
        self.open_loop_tree=ttk.Treeview(self.open_loop_editor,columns=('start','ring','target'),
            show='tree headings',height=2,selectmode='browse')
        for column,label,width in [('#0','组',55),('start','起点',60),('ring','四点顺序',300),('target','终点',60)]:
            self.open_loop_tree.heading(column,text=label);self.open_loop_tree.column(column,width=width,minwidth=45)
        self.open_loop_tree.pack(fill='x',padx=3,pady=2)
        self.open_loop_tree.bind('<<TreeviewSelect>>',self._open_loop_selection_changed)

    def _sync_route_actions(self):
        if not hasattr(self,'planning_task_var'):return
        owned=self._timed_mix_owned
        ordinary=owned and self._timed_mix_kind=='open_loop' and getattr(self,'_open_loop_running_kind','') in ('规划移动路径','多组四宫格')
        self.open_loop_kind_combo.config(state='disabled' if owned else 'readonly')
        self.open_loop_start_btn.config(state='normal' if not self._route_edit_locked() else 'disabled')
        self.manual_step_btn.config(state='normal' if not self._route_edit_locked() or (ordinary and self._timed_mix.manual) else 'disabled')
        if hasattr(self,'route_clear_btn'):
            self.route_clear_btn.config(state='disabled' if self._route_edit_locked() else 'normal')

    def on_open_loop_kind_changed(self,_event=None):
        if self._timed_mix_owned:
            self.open_loop_kind_var.set(getattr(self,'_open_loop_running_kind','规划移动路径'))
            return
        multi=self.open_loop_kind_var.get()=='多组四宫格'
        if multi or self._operator_only:self.cse_plan_btn.pack_forget()
        else:self.cse_plan_btn.pack(side='right',padx=3)
        visual=self.open_loop_kind_var.get() in (*BENCH_KINDS.values(),LAYOUT_KIND)
        zju=visual or self.open_loop_kind_var.get()==ZJU
        separate=hasattr(self,'bench_pause_btn')
        if separate:
            self.open_loop_step_btn=self.bench_step_btn if zju else self.manual_step_btn
            self.open_loop_pause_btn=self.bench_pause_btn if zju else self.manual_pause_btn
            self._show_planning_task(self.open_loop_kind_var.get())
        self.open_loop_start_btn.config(text='开始执行' if separate else '从第 0 拍开始' if zju else '开始开环')
        self.open_loop_advance_combo.config(state='disabled' if zju and not separate else 'readonly')
        if zju:
            if not separate:self.open_loop_advance_var.set('人工单步')
            self.open_loop_status_var.set('请核对六个已加样出口：'+'、'.join(map(str,sorted(THROATS.values())))+
                '；出口常开，大池关；405 禁用，406 不启用。缺样请暂停加样')
            if not separate:
                self.zju_review_btn.pack(side='left',padx=3)
                self.zju_checkpoint_btn.pack(side='left',padx=3)
            if visual:
                self.zju_checkpoint_btn.pack_forget()
                self.open_loop_status_var.set('请在路径规划页按实时供液池规划；规划不通电')
        else:
            self.zju_review_btn.pack_forget()
            self.zju_checkpoint_btn.pack_forget()
        self.open_loop_pause_btn.config(text='暂停' if zju else '暂停/继续')
        if multi and not self._operator_only:self.open_loop_editor.pack(fill='x')
        else:self.open_loop_editor.pack_forget()
        self._open_loop_preview=multi
        self._open_loop_plan=None
        if not self._operator_only:self._open_loop_set_legacy_visible(not multi)
        else:
            if multi:self.route_cycles_field.pack(side='left')
            else:self.route_cycles_field.pack_forget()
            if multi:self.ring_row.pack(fill='x')
            else:self.ring_row.pack_forget()
            if not multi and not zju:self.route_pick_row.pack(fill='x')
            else:self.route_pick_row.pack_forget()
            if not multi and self.open_loop_pick_var.get()=='四点':self.open_loop_pick_var.set('起点')
            if not zju:
                self.route_info.set(f'已有 {len(self.open_loop_groups)} 条四宫格路线' if multi else self._route_summary())
                self.open_loop_status_var.set('请点起点，再点终点' if multi else '按选择顺序配对各滴起点与终点')
            self._sync_route_actions()
        self._refresh_matrix_legend(manual=False)
        self._draw_matrix_canvas()

    def _open_loop_set_legacy_visible(self,visible):
        # Keep the editor and canvas usable without deleting legacy controls.
        parent=self.open_loop_controls_frame.master
        if not visible:
            for widget in parent.winfo_children():
                if widget is not self.open_loop_controls_frame and widget.winfo_manager()=='pack':
                    self._open_loop_hidden_rows[widget]=widget.pack_info()
                    widget.pack_forget()
        else:
            for widget,info in self._open_loop_hidden_rows.items():widget.pack(**info)
            self._open_loop_hidden_rows.clear()

    def _refresh_open_loop_groups(self):
        tree=self.open_loop_tree
        tree.delete(*tree.get_children())
        for group in self.open_loop_groups:
            tree.insert('', 'end',iid=group['group_id'],text=group['group_id'],values=(
                group['start'] if group['start'] is not None else '—',
                ' → '.join(map(str,group['ring'])) or '待选四点',
                group['target'] if group['target'] is not None else '—'))
        if self._open_loop_selected and tree.exists(self._open_loop_selected):
            tree.selection_set(self._open_loop_selected)
        self._draw_matrix_canvas()

    def _open_loop_selection_changed(self,_event=None):
        if self.open_loop_tree.selection():self._open_loop_selected=self.open_loop_tree.selection()[0]

    def _open_loop_group(self):
        return next((g for g in self.open_loop_groups if g['group_id']==self._open_loop_selected),None)

    def open_loop_add_group(self):
        if self._timed_mix_owned:return None
        gid=f'G{self._open_loop_next_id}';self._open_loop_next_id+=1
        self.open_loop_groups.append(dict(group_id=gid,start=None,ring=[],target=None))
        self._open_loop_selected=gid;self._open_loop_plan=None
        if self._operator_only:self.open_loop_pick_var.set('起点')
        self._refresh_open_loop_groups();return gid

    def open_loop_delete_group(self):
        if self._timed_mix_owned:return
        self.open_loop_groups[:]=[g for g in self.open_loop_groups if g['group_id']!=self._open_loop_selected]
        self._open_loop_selected=self.open_loop_groups[0]['group_id'] if self.open_loop_groups else None
        self._open_loop_plan=None;self._refresh_open_loop_groups()

    def open_loop_clear_groups(self):
        if self._timed_mix_owned:return
        self.open_loop_groups.clear();self._open_loop_selected=None;self._open_loop_plan=None
        self._refresh_open_loop_groups()

    def open_loop_clear_ring(self):
        if self._timed_mix_owned:return
        group=self._open_loop_group()
        if group is not None:group['ring'].clear()
        self._open_loop_plan=None;self._refresh_open_loop_groups()

    def open_loop_handle_cell(self,cell):
        if self._timed_mix_owned or self.auto_running or self._experiment_active:
            self.log('任务运行中，开环组选点已忽略');return
        if not is_core_cell(cell):
            self.open_loop_status_var.set('四宫格任务请选择核心1–400电极');return
        group=self._open_loop_group()
        if group is None:
            self.open_loop_status_var.set('请先添加并选择一个任务组');return
        eid=electrode_id(*cell,self.cols);role=self.open_loop_pick_var.get()
        if role=='四点':
            if eid in group['ring'] or len(group['ring'])==4:
                self.open_loop_status_var.set('四点须互异；重新选择请先“清选四点”');return
            group['ring'].append(eid)
        else:group['start' if role=='起点' else 'target']=eid
        self._open_loop_plan=None;self._refresh_open_loop_groups()
        self.open_loop_status_var.set(f'{group["group_id"]} 已设置{role}：{eid}；尚未执行')

    def _open_loop_view_active(self):
        return self._open_loop_preview or (self._timed_mix_owned and self._timed_mix_kind=='open_loop')

    def _open_loop_edit_active(self):
        return self.open_loop_kind_var.get()=='多组四宫格'

    def precheck_open_loop(self):
        if self._timed_mix_owned:
            self.open_loop_status_var.set('运行期间不能重新编译任务');return None
        try:
            if self.is_simulation_mode():
                active=self._active_electrode_ids()
            else:
                with self.electrode_event_stream.lock:
                    # A disconnected operator may still preview geometry; never
                    # substitute button colors for an acknowledged real state.
                    active=(frozenset(self.electrode_event_stream.active)
                            if self.electrode_event_stream.known else None)
            if self.open_loop_kind_var.get() in (*BENCH_KINDS.values(),LAYOUT_KIND):
                if not getattr(self,'_letter_observer',None):raise ValueError('请先用实时画面规划所选字形')
                letter=self.open_loop_kind_var.get().split()[0]
                candidate,self._bench_start_evidence=self._letter_observer.checked_bench(letter)
                plan=candidate.bind_initial(active or ())
            elif self.open_loop_kind_var.get()==ZJU:
                plan=load_zju(active or ())
            elif self.open_loop_kind_var.get()=='多组四宫格':
                if getattr(self,'_ring_draft',[]):raise ValueError('当前起终点尚未配完，请补全或撤销')
                tasks=[FourCellTask(g['group_id'],g['start'],tuple(g['ring']),g['target']) for g in self.open_loop_groups]
                missing=four_cell_missing_fields(tasks)
                if missing:
                    self._open_loop_selected=next(iter(missing))
                    self._refresh_open_loop_groups()
                    self.open_loop_tree.see(self._open_loop_selected)
                    raise ValueError('；'.join(f'{group}未设置'+ '、'.join(fields) for group,fields in missing.items()))
                plan=compile_four_cell_tasks(tasks,self.open_loop_cycles_var.get(),initial_active_ids=active or ())
            elif self._operator_only and self._route_pairs:
                plan=compile_picked_routes(self._route_pairs,self.obstacle_cells,active or (),self.hardware_reminder_ids)
            else:
                if self.operation_var.get()!=self.OP_MOVE:raise ValueError('规划移动路径入口仅执行“移动”；四宫格请选择多组入口')
                missing=[name for name,cell in (('起点',self.start_cell),('终点',self.goal_cell)) if cell is None]
                if missing:raise ValueError('移动任务未设置'+ '、'.join(missing))
                path=list(self.path)
                blocked=self._routing_obstacles(self.start_cell,self.goal_cell)
                if self._operator_only:
                    blocked.update(self.obstacle_cells)
                    blocked.update(cell_from_electrode_id(i) for i in self.hardware_reminder_ids)
                if not path or path[0]!=self.start_cell or path[-1]!=self.goal_cell or blocked.intersection(path):
                    path=self.planner.plan(self.start_cell,self.goal_cell,blocked)
                if not path:raise ValueError('尚无可执行路径')
                ids=tuple(electrode_id(*cell,self.cols) for cell in path)
                plan=compile_routes({'移动':ids},initial_active_ids=active or ())
            # Validate dwell now, before creating any journal or controlling outputs.
            TimedPlanSequence(plan,self.open_loop_dwell_var.get())
        except (ValueError,TypeError,OSError,tk.TclError) as exc:
            self._open_loop_plan=None;self.open_loop_status_var.set(f'预检拒绝：{exc}')
            self.log(f'开环预检拒绝：{exc}');return None
        self._open_loop_plan=plan;self._open_loop_preview=True
        state=(f'启动待关{sorted(plan.startup_clear_ids)}；额外保持{sorted(plan.hold_ids)}'
               if active is not None else '仅检查路径；电极状态未确认，不能启动')
        detour='已自动绕行；' if getattr(plan,'used_detour_search',False) else ''
        self.open_loop_status_var.set(f'预检通过：{len(plan.routes)}组／{plan.length-1}同步步；{detour}{state}；未发电极命令，不证明实际到达')
        self._draw_matrix_canvas();return plan

    def _open_loop_state_rejection(self, expected=None):
        real=not self.is_simulation_mode()
        if real and getattr(getattr(self, "ser", None), "matrix_blocked", False) is True:
            return "请等待双路状态稳定或处理故障"
        with self.electrode_event_stream.lock:
            if real and not self.electrode_event_stream.known:
                return '完整电极状态未知，请重新同步ALL_OFF'
            if self.electrode_event_stream.pending:
                return '已有在途电极事务'
            if real and expected is not None and self.electrode_event_stream.active != expected:
                return '已确认电极状态已改变，请重新预检'
        return ''

    def _zju_authorize(self):
        return BENCH_LIMITS


    def start_open_loop(self,manual=None,*,visual=False):
        kind=self.open_loop_kind_var.get()
        if visual and (kind!=LAYOUT_KIND or self.is_simulation_mode() or manual is not False):
            return False
        if kind in (*BENCH_KINDS.values(),LAYOUT_KIND):
            def mode_matches():
                if kind!=LAYOUT_KIND:return True
                from .bench_layout_desk import CLOCK,MANUAL,VISION
                return manual is not None and self.layout_desk.mode.get()==(VISION if visual else MANUAL if manual else CLOCK)
            if not mode_matches():return False
            if not self.is_connected or self._timed_mix_owned or not getattr(self,'_letter_observer',None):
                self.open_loop_status_var.set('请先实时规划、连接串口，确认无在途任务');return False
            try:candidate,_=self._letter_observer.checked_bench(kind.split()[0])
            except ValueError as exc:self.open_loop_status_var.set(str(exc));return False
            if visual:
                revision=self._letter_observer.copper.revision
                if not revision:
                    self.open_loop_status_var.set('本次装夹尚无电极定位参考，未启动');return False
            description=(f'请核对当前液滴起点 {sorted(i for i in candidate.positions_at(0).values() if i<=400)}、'
                         '通道、障碍和余液。' if kind==LAYOUT_KIND else '请确认芯片方向正确、核心阵列已清场，')
            pacing=('此后按设定停留时间自动走下一拍。' if kind==LAYOUT_KIND and manual is False else '此后由人工逐拍推进。')
            if visual:
                pacing='本次会实际切换电极：先建立起始保持，之后每拍全部通过视觉核对才自动推进，终拍保持。确认允许执行这条路线？'
            if not messagebox.askyesno('开始实物规划任务',
                    f'{kind}：{len(candidate.routes)} 条路线。'+description+
                    f'本次出口 {sorted(candidate.run_outlets if kind==LAYOUT_KIND else candidate.hold_ids)}。从第 0 拍开始。'+pacing+'是否继续？',
                    default='no',parent=self.root):return False
            try:unchanged=self._letter_observer.checked_bench(kind.split()[0])[0] is candidate
            except ValueError:unchanged=False
            if (self.open_loop_kind_var.get()!=kind or not unchanged or not mode_matches()
                    or (visual and self._letter_observer.copper.revision!=revision)):
                self.open_loop_status_var.set('确认期间方案发生变化，未启动');return False
        if (self._timed_mix_owned or self.auto_running or self._experiment_active
                or self.planning_jobs.is_active or self.hardware_auto_owned or self.hardware_state_uncertain):
            self.open_loop_status_var.set('启动拒绝：已有任务占用或硬件状态不明');return False
        if not self.is_simulation_mode() and not self.is_connected:
            self.open_loop_status_var.set('启动拒绝：串口未连接');return False
        reason=self._open_loop_state_rejection()
        if reason:
            self.open_loop_status_var.set(f'启动拒绝：{reason}');return False
        plan=self.precheck_open_loop()
        if plan is None:return False
        initial=plan.hold_ids | plan.startup_clear_ids
        reason=self._open_loop_state_rejection(initial)
        if reason:
            self.open_loop_status_var.set(f'启动拒绝：{reason}');return False
        manual=self.open_loop_advance_var.get()=='人工单步' if manual is None else bool(manual)
        if isinstance(plan,GlobalPlan):
            if kind!=LAYOUT_KIND:manual=True
            self._zju_limits=self._zju_authorize()
            if self._zju_limits is None:return False
            reason=plan.limit_reason(0,self._zju_limits) or self._open_loop_state_rejection(initial)
            if reason:
                self.open_loop_status_var.set(reason);return False
        dwell=.1 if visual else self.open_loop_dwell_var.get()
        seq=ZjuSequence(plan,dwell) if isinstance(plan,GlobalPlan) else TimedPlanSequence(plan,dwell,manual=manual)
        if kind==LAYOUT_KIND:
            seq.clock_enabled=not (manual or visual);seq.layout_mode_selectable=False
            seq.visual_enabled=visual
            if visual:
                seq.visual_revision=revision
                seq.visual_domain=self.layout_desk.frozen[0]
                seq.visual_generation=self.layout_desk.frozen[4]
        return self._start_open_loop_session(seq,initial)

    def _checkpoint_baseline(self):
        if (self.open_loop_kind_var.get()!=ZJU or self._timed_mix_owned or self.auto_running
                or self._experiment_active or self.planning_jobs.is_active or self.hardware_auto_owned
                or self.hardware_state_uncertain or self._timed_mix_worker is not None):
            raise ValueError('请先确认任务已停止且设备状态已知')
        if not self.is_simulation_mode() and not self.is_connected:
            raise ValueError('串口未连接；重新连接会先同步全关')
        reason=self._open_loop_state_rejection()
        if reason:raise ValueError(reason)
        if self.is_simulation_mode():return frozenset(self._active_electrode_ids())
        with self.electrode_event_stream.lock:
            return frozenset(self.electrode_event_stream.active)

    def resume_zju_checkpoint(self):
        stream=self.electrode_event_stream
        changed=[]
        def watch(event):
            if event['event']!='initial_state':changed.append(True)
        stream.subscribe(watch)
        try:
            initial=self._checkpoint_baseline()
            context=(self.mode_var.get(),self.ser)
            plan=load_zju()
            source=previous_run(self.open_loop_output_root,plan,self.is_simulation_mode())
            choice=choose_checkpoint(self.root,plan,initial,source)
            if choice is None:return False
            if (changed or self._checkpoint_baseline()!=initial or context!=(self.mode_var.get(),self.ser)):
                raise ValueError('确认期间设备或电极状态变化，请重新核对')
            checkpoint=CheckpointHold.from_plan(plan,*choice)
            self._zju_limits=BENCH_LIMITS
            reason=plan.limit_reason(checkpoint.phase,self._zju_limits)
            if reason:raise ValueError(reason)
            checkpoint.validate_baseline(initial)
            seq=ZjuSequence(plan,self.open_loop_dwell_var.get())
            return self._start_open_loop_session(seq,initial,checkpoint,source)
        except (ValueError,TypeError,OSError,tk.TclError) as exc:
            self.open_loop_status_var.set(f'续做拒绝：{exc}')
            return False
        finally:stream.unsubscribe(watch)

    def _start_open_loop_session(self,seq,initial,checkpoint=None,source=None):
        plan=seq.plan
        settings=dict(kind=self.open_loop_kind_var.get(),dwell_s=seq.dwell_s,manual=seq.manual,
            cycles=self.open_loop_cycles_var.get(),groups=[dict(g,ring=list(g['ring'])) for g in self.open_loop_groups])
        if isinstance(plan,GlobalPlan):
            settings.update(zju_limits=self._zju_limits,source_pools=sorted(POOLS),operator_pose_resume=True,
                            loaded_outlets=sorted(THROATS.values()),loading_basis='operator_not_vision',
                            planned_drops_per_pool=5,always_on_outlets=sorted(HOLD_ONLY),target_offset_rc=TARGET_OFFSET,
                            overlap_hold_after_ack_s=OVERLAP_HOLD_S,
                            dispense_rule=DISPENSE_RULE)
            if settings['kind'] in (*BENCH_KINDS.values(),LAYOUT_KIND):
                letter=settings['kind'].split()[0]
                settings.update(pattern=letter,source_pools=sorted(p for p,t in THROATS.items() if t in plan.run_outlets),
                    loaded_outlets=sorted(plan.run_outlets),always_on_outlets=sorted(plan.run_outlets),
                    planned_drops_per_pool=dict(Counter(p[0] for p in plan.pulls.values())),
                    target_offset_rc=OFFSETS.get(letter,(0,0)),loading_basis=('live_core_and_pools_operator_checked'
                        if letter==CUSTOM else 'live_pool_vision_outlets_operator_checked'),
                    pool_evidence=self._bench_start_evidence)
                if letter==CUSTOM:
                    settings['visual_execution']=getattr(seq,'visual_enabled',False)
                    settings['manual']=not (seq.clock_enabled or settings['visual_execution'])
        if checkpoint:
            settings['checkpoint']=dict(phase=checkpoint.phase,stretched=checkpoint.stretched,source_run=source,
                basis='operator_pose',previous_confirmed_active=sorted(initial),
                action='adopt' if initial else 'restore_hold_from_confirmed_off')
        try:
            self._open_loop_journal=OpenLoopJournal(self.open_loop_output_root,plan,settings,
                simulation=self.is_simulation_mode(),stream=self.electrode_event_stream)
        except OSError as exc:
            self.open_loop_status_var.set(f'日志创建失败，未执行：{exc}');return False
        self._open_loop_output_dir=self._open_loop_journal.output
        if 'pattern' in settings:
            try:
                candidate,_=self._letter_observer.checked_bench(settings['pattern'])
                if (self.open_loop_kind_var.get()!=settings['kind'] or candidate.routes!=plan.routes
                        or self._open_loop_state_rejection(initial)):
                    raise ValueError('供液方案或电极基准已改变')
            except ValueError as exc:
                self._open_loop_journal.finish('prestart_rejected',self._active_electrode_ids())
                self._open_loop_journal=None;self.open_loop_status_var.set(f'启动前复核失败：{exc}；未发命令')
                return False
        self._open_loop_plan=plan;self._open_loop_preview=True
        self._open_loop_running_kind=self.open_loop_kind_var.get()
        self._timed_mix=seq;self._timed_mix_mode=self.mode_var.get()
        self._timed_mix_kind='open_loop';self._timed_mix_owned=True
        if self._operator_only and hasattr(self,'planning_manual_var'):self.planning_manual_var.set(False)
        self._sync_route_actions()
        if isinstance(plan,GlobalPlan) and hasattr(self,'bench_letter_select'):
            self.bench_letter_select.config(state='disabled')
        if 'pattern' in settings:
            self._letter_observer.bench_candidate=None
            self._letter_observer.close()
        self._init_open_loop_manual(plan)
        self._timed_mix_step_requested=False
        self._timed_mix_release_requested=False;self._timed_mix_disconnect_requested=False
        if not self.is_simulation_mode():
            # Normalize the view used by the shared manual/delta worker to the
            # frozen, confirmed baseline, without sending any electrode output.
            for eid in self._active_electrode_ids() ^ initial:
                self.update_ui_only(eid,eid in initial)
        if checkpoint:
            reason=self._open_loop_state_rejection(initial)
            if reason or self._active_electrode_ids()!=initial:
                self.log(reason or '续做基准状态已改变');seq.stop();self._timed_mix_tick();return False
            cmd=seq.begin_checkpoint(checkpoint,initial,time.monotonic())
            self._open_loop_journal.step('checkpoint_adopted' if cmd is None else 'checkpoint_hold_request',
                checkpoint.phase,checkpoint.active,plan.positions_at(checkpoint.phase))
            if self._open_loop_journal.error:
                seq.stop();self._timed_mix_tick();return False
            if cmd is None:
                if not self.is_simulation_mode():self._open_loop_release_required=True
                self._show_zju_checkpoint(checkpoint)
            else:
                self.open_loop_status_var.set(f'仅建立第 {checkpoint.phase} 拍保持；等待回执，不走下一拍')
                self._timed_mix_submit(cmd)
        elif getattr(seq,'visual_enabled',False):
            self.log(f'视觉闭环已授权：{len(plan.routes)}组，共{plan.length-1}同步步；逐拍等待视觉确认')
        else:self.log(f'开环任务启动：{len(plan.routes)}组，共{plan.length-1}同步步；视觉不触发电极切换')
        self._timed_mix_tick()
        if isinstance(plan,GlobalPlan) and not self.is_simulation_mode():
            self._watch_letter()
        return True

    def _watch_letter(self,open_window=False,letter='CSE',bench=False):
        try:from .live_letter_preview import observe
        except ImportError as exc:
            self.open_loop_live_status_var.set(f'实时只读不可用，请使用视觉环境：{exc}');return
        observe(self,open_window,letter,bench)

    def _show_zju_checkpoint(self,target):
        self._zju_applied_ns=time.perf_counter_ns()
        self.open_loop_step_btn.config(text='仅收尾本拍' if target.stretched else '单步')
        text=(f'重新计时 {OVERLAP_HOLD_S:g} 秒后点“仅收尾本拍”，不进入下一拍' if target.stretched else
              f'点“单步”才执行第 {target.phase+1} 拍')
        self.open_loop_status_var.set(f'从第 {target.phase} 拍续做（人工核位）；{text}')
        self._draw_matrix_canvas()

    def _zju_enter_refill(self,event):
        seq=self._timed_mix;phase=seq.index-1
        seq.suspended=True;self._timed_mix_step_requested=False
        self._zju_refill=Refill(seq.plan,phase)
        if self._open_loop_running_kind==LAYOUT_KIND and not getattr(seq,'visual_enabled',False):
            from .bench_layout_desk import MANUAL
            seq.layout_mode_selectable=False;self.layout_desk.mode.set(MANUAL)
        self.open_loop_pause_btn.config(text='恢复' if self._open_loop_running_kind==LAYOUT_KIND else '恢复此拍')
        if not self.is_simulation_mode() and not getattr(seq,'visual_enabled',False):self.zju_manual_confirm_btn.pack(side='left',padx=3)
        self._open_loop_journal.step(event,phase,seq.plan.active_at(phase),seq.plan.positions_at(phase))
        self.open_loop_status_var.set(f'第 {phase} 拍已暂停；出口保持开，依次开第一格、第二格，双开及三开各保持 {OVERLAP_HOLD_S:g} 秒，最后只关第一格')
        if self._open_loop_running_kind==LAYOUT_KIND:
            self.open_loop_status_var.set(f'第 {phase} 拍已暂停，保持当前电极。可直接点击左下电极；恢复前请核对本拍。')


    def pause_resume_open_loop(self):
        if not self._timed_mix_owned or self._timed_mix_kind!='open_loop':return
        if isinstance(self._open_loop_plan,GlobalPlan):
            seq=self._timed_mix
            if getattr(seq,'clock_enabled',False):
                seq.clock_enabled=False
                self.log('暂停已解除定时步进；认拍恢复后由人工单步推进')
            self._timed_mix_step_requested=False
            if not seq.running:return
            seq.operator_next=None
            if seq.suspended and getattr(seq,'visual_enabled',False):
                base=seq.plan.active_at(seq.index-1) if seq.index else None
                d=self.layout_desk
                if (base is None or not self.is_connected or self.hardware_state_uncertain
                        or self._timed_mix_release_requested or self._timed_mix_disconnect_requested
                        or seq.pending is not None or self._timed_mix_worker is not None
                        or self._open_loop_manual_queue or self._open_loop_manual_inflight
                        or self._open_loop_state_rejection(base) or self._active_electrode_ids()!=base):
                    self.open_loop_status_var.set('不能恢复：先核对本拍保持电极并等待全部回执');return
                if (d.generation!=seq.visual_generation or not d.detecting or not d.live_domain(seq.visual_domain)
                        or self._letter_observer.copper.revision!=seq.visual_revision):
                    self.open_loop_status_var.set('相机或参考不匹配，不能恢复；请停止后重新规划');return
                seq.resume_known(seq.index-1,base,time.monotonic())
                self._zju_applied_ns=time.perf_counter_ns()
                self._zju_refill=None
                self._open_loop_journal.step('vision_reacquire_after_resume',seq.index-1,base,seq.plan.positions_at(seq.index-1))
                self.open_loop_pause_btn.config(text='暂停')
                self.open_loop_status_var.set('已恢复本拍，重新等待五个有效帧');return
            if isinstance(seq.pending,ResumeHold):
                self.open_loop_status_var.set('正在确认本拍保持电极；不会自动走下一拍');return
            if (self._open_loop_running_kind==LAYOUT_KIND and not seq.suspended and
                    (seq.pending is not None or self._timed_mix_worker is not None or seq.transfer_ack_at is not None or not seq.index)):
                seq.pause_after_phase=True
                self.open_loop_status_var.set('暂停已请求，等待本拍收尾及回执；不执行下一拍');return
            if seq.suspended and self._zju_refill is None:
                if self._timed_mix_worker is not None or seq.pending is not None:
                    self.open_loop_status_var.set('请先等待在途回执');return
                if seq.transfer_ack_at is None and seq.index:
                    if self._open_loop_state_rejection(seq.plan.active_at(seq.index-1)):return
                    self._zju_enter_refill('refill_pause');return
                seq.suspended=False;self.open_loop_pause_btn.config(text='暂停')
                self.open_loop_status_var.set('继续未完成的当前拍，不自动走下一拍');return
            if seq.pending is not None or self._timed_mix_worker is not None or seq.transfer_ack_at is not None or not seq.index:
                if not seq.suspended:
                    seq.suspended=True;self.open_loop_pause_btn.config(text='继续当前拍')
                self.open_loop_status_var.set('已暂停；在途事务等回执，加样须先完成当前拍');return
            if seq.suspended:
                if self.is_simulation_mode():
                    base=seq.plan.active_at(seq.index-1)
                    if self._active_electrode_ids()==base:
                        seq.resume_known(seq.index-1,base,time.monotonic());self._zju_refill=None
                        self.open_loop_pause_btn.config(text='暂停')
                        self.open_loop_status_var.set('控制预演：恢复原模拟拍，未使用实物相机')
                    return
                from .zju_live_phase import start_recognition
                start_recognition(self)
            else:
                base=seq.plan.active_at(seq.index-1)
                if self._open_loop_state_rejection(base) or self._active_electrode_ids()!=base:
                    self.open_loop_status_var.set('电极状态不一致，不能进入手动操作');return
                self._zju_enter_refill('refill_pause')
            return
        if self._timed_mix.paused:
            self._timed_mix.resume(time.monotonic());text='已继续，重新等待当前停留时间'
        else:
            self._timed_mix.pause();self._timed_mix_step_requested=False;text='已暂停后续步进，保持电极'
        self.open_loop_status_var.set(text)

    def zju_manual_confirm(self):
        seq=self._timed_mix;r=getattr(self,'_zju_refill',None)
        if getattr(seq,'visual_enabled',False):return
        hold_only=self._open_loop_running_kind==LAYOUT_KIND
        if (r is None or not self._open_loop_manual_ready() or not seq.suspended
                or seq.pending is not None or self._zju_recognizing is not None
                or self._timed_mix_worker is not None or self._open_loop_manual_queue or self._open_loop_manual_inflight):
            self.open_loop_status_var.set('请先暂停，等待操作回执或相机认拍结束');return
        phase=simpledialog.askinteger('人工确认拍号','请填写你在芯片上实际核对的当前拍号（不是下一拍）：',
            initialvalue=r.phase,parent=self.root,minvalue=0,maxvalue=seq.plan.length-(1 if hold_only else 2))
        if phase is None:return
        loc=seq.plan.positions_at(phase)
        cells='、'.join(f'{d}:{eid}' for d,eid in loc.items() if eid not in POOLS) or '尚未出滴'
        action=('只恢复本拍电极，不步进。' if hold_only else
                f'将恢复本拍保持，再执行第 {phase+1} 拍：{sorted(seq.plan.moved_at(phase+1).values())}。')
        if not messagebox.askyesno('人工确认本拍' if hold_only else '人工确认，仅走一拍',
                f'请对照芯片确认第 {phase} 拍：{cells}。确认身份、出口、拖尾和通道无误。\n'
                +action+'\n'
                '本次记录为人工确认，不是视觉到位。是否执行？',default='no',parent=self.root):return
        if seq is not self._timed_mix or r is not self._zju_refill:return
        try:self._zju_restore_matched(phase,operator=True)
        except (ValueError,OSError) as exc:self.open_loop_status_var.set(f'未执行：{exc}')

    def _zju_restore_matched(self,phase,*,operator=False):
        seq=self._timed_mix;r=self._zju_refill
        if getattr(seq,'visual_enabled',False):raise ValueError('视觉执行只能重新核对本拍')
        if (not self._open_loop_manual_ready() or r is None or not seq.suspended or seq.pending is not None
                or self._timed_mix_worker is not None
                or self._open_loop_manual_queue or self._open_loop_manual_inflight
                or self._active_electrode_ids()!=r.active or self._open_loop_state_rejection(r.active)):
            raise ValueError('电极确认或暂停状态已改变')
        if len(seq.plan.active_at(phase))>self._zju_limits[1]:raise ValueError('本拍超过导通上限')
        final=seq.plan.active_at(phase)
        reason=r.overlap_rejection(final,time.monotonic())
        if reason:raise ValueError(reason)
        r.authority='operator' if operator else 'pose'
        advance=operator and self._open_loop_running_kind!=LAYOUT_KIND
        if advance:
            if not 0<=phase<seq.plan.length-1:raise ValueError('没有下一拍')
            reason=seq.plan.limit_reason(phase+1,self._zju_limits)
            if reason:raise ValueError(reason)
            self._open_loop_journal.step('operator_confirmed_pose_and_one_step',phase,r.active,seq.plan.positions_at(phase))
            if self._open_loop_journal.error:raise ValueError('日志写入失败')
            seq.operator_next=phase+1
        elif operator:
            seq.operator_next=None
            self._open_loop_journal.step('operator_confirmed_pose_only',phase,r.active,seq.plan.positions_at(phase))
            if self._open_loop_journal.error:raise ValueError('日志写入失败')
        if r.active==seq.plan.active_at(phase):
            self._open_loop_journal.step('operator_known_hold' if operator else 'pose_matched_known_hold',
                                         phase,r.active,seq.plan.positions_at(phase))
            if self._open_loop_journal.error:raise ValueError('日志写入失败')
            seq.resume_known(phase,r.active,time.monotonic());self._zju_refill=None
            if self._open_loop_running_kind==LAYOUT_KIND:seq.layout_mode_selectable=True
            self.open_loop_pause_btn.config(text='暂停')
            self.zju_manual_confirm_btn.pack_forget()
            self.open_loop_status_var.set(f'人工确认第 {phase} 拍；等待停留后仅走第 {phase+1} 拍' if advance else
                                         f'已恢复第 {phase} 拍，无需重发保持电极；不自动步进')
            return
        cmd=seq.request_restore(phase,r.active,time.monotonic())
        self._open_loop_on_request(cmd)
        if self._open_loop_journal.error:
            seq.stop();self._timed_mix_tick();return
        self._timed_mix_submit(cmd)


    def step_open_loop(self):
        if self.open_loop_kind_var.get() in (*BENCH_KINDS.values(),LAYOUT_KIND) and not self._timed_mix_owned:
            self.open_loop_status_var.set('尚无字形任务；请先规划并从第 0 拍开始');return False
        if self.open_loop_kind_var.get()==ZJU and not self._timed_mix_owned:
            self.open_loop_status_var.set('从中途继续请点“从已有拍续做”；单步不启动新任务');return False
        if not self._timed_mix_owned:return self.start_open_loop(manual=True)
        if self._timed_mix_kind!='open_loop' or self._timed_mix.pending is not None:return False
        plan=self._open_loop_plan
        if isinstance(plan,GlobalPlan):
            seq=self._timed_mix
            if getattr(seq,'clock_enabled',False) or getattr(seq,'visual_enabled',False):return False
            if seq.operator_next is not None or getattr(seq,'pause_after_phase',False):return False
            if not seq.running or not 0<seq.index<plan.length or self._timed_mix_worker is not None:return False
            if seq.suspended or (seq.transfer_ack_at is not None and not seq.manual_trim):
                self.open_loop_status_var.set('当前拍已暂停或三极保持尚未收尾；本次点击不排队');return False
            if seq.deadline is not None and time.monotonic()<seq.deadline:
                self.open_loop_status_var.set('尚在本拍最短停留时间内，本次点击不排队');return False
            base=seq.active_id if seq.manual_trim else plan.active_at(seq.index-1)
            reason=(plan.limit_reason(seq.index,self._zju_limits) or self._open_loop_state_rejection(base)
                    or ('画布与本拍回执不一致' if self._active_electrode_ids()!=base else ''))
            if reason:
                self.open_loop_status_var.set(reason);self.log(reason);return False
        elif self._operator_only:
            seq=self._timed_mix
            if (not seq.manual or seq.paused or not seq.running or not 0<seq.index<plan.length
                    or self._timed_mix_worker is not None or self._timed_mix_step_requested
                    or self._timed_mix_release_requested or self._timed_mix_disconnect_requested
                    or (seq.deadline is not None and time.monotonic()<seq.deadline)):
                self.open_loop_status_var.set('本拍尚不能步进，本次点击不排队');return False
        if not self._operator_only or isinstance(plan,GlobalPlan):self._timed_mix.pause()
        self._timed_mix_step_requested=True
        self._timed_mix_tick();return True

    def _open_loop_on_request(self,target):
        if isinstance(target,ResumeHold):
            who=self._zju_refill.authority
            self._open_loop_journal.step(who+'_hold_request',
                target.phase,target.active,self._open_loop_plan.positions_at(target.phase));return
        if isinstance(target,StartupClear):
            self.open_loop_status_var.set(f'启动准备：关闭路径电极{sorted(target.ids)}，等待确认')
            return
        phase=self._timed_mix.index
        if isinstance(target,DispenseCommand):
            self._open_loop_journal.step('release_first_request' if target.restoring else 'stretch_request',
                phase,target.active,self._open_loop_plan.positions_at(phase))
        else:
            self._open_loop_journal.step('request',phase,self._open_loop_composed_targets(phase),self._open_loop_plan.positions_at(phase))

    def _open_loop_on_applied(self,target,at):
        if isinstance(target,CheckpointHold):
            self._open_loop_journal.step('checkpoint_hold_simulated' if self.is_simulation_mode()
                else 'checkpoint_hold_applied',target.phase,target.active,self._open_loop_plan.positions_at(target.phase),at)
            if self._open_loop_state_rejection(target.active) or self._active_electrode_ids()!=target.active:
                self.hardware_state_uncertain=True;self._timed_mix.stop();return
            self._show_zju_checkpoint(target);return
        if isinstance(target,ResumeHold):
            self._zju_applied_ns=time.perf_counter_ns()
            who=self._zju_refill.authority
            self._open_loop_journal.step(who+'_hold_applied',
                target.phase,self._active_electrode_ids(),self._open_loop_plan.positions_at(target.phase),at)
            if self._open_loop_state_rejection(target.active) or self._active_electrode_ids()!=target.active:
                self.hardware_state_uncertain=True;self._timed_mix.stop();return
            self._zju_refill=None;self.open_loop_pause_btn.config(text='暂停')
            if self._open_loop_running_kind==LAYOUT_KIND:self._timed_mix.layout_mode_selectable=True
            self.zju_manual_confirm_btn.pack_forget()
            self.open_loop_status_var.set(f'人工确认，等待执行第 {target.phase+1} 拍' if self._timed_mix.operator_next is not None else
                f'已恢复第 {target.phase} 拍；点“单步”才走下一拍' if
                target.phase+1<self._open_loop_plan.length else '已恢复终拍，不再步进')
            self._draw_matrix_canvas();return
        if isinstance(target,DispenseCommand):
            if target.restoring:self.open_loop_step_btn.config(text='步进' if self._open_loop_running_kind==LAYOUT_KIND else '单步')
            stage='release_first' if target.restoring else 'stretch'
            event=stage+('_simulated_applied' if self._timed_mix_mode=='仿真' else '_applied_confirmed')
            self._open_loop_journal.step(event,target.phase,self._active_electrode_ids(),
                self._open_loop_plan.positions_at(target.phase),at)
            if not target.restoring:
                self.open_loop_status_var.set(f'第 {target.phase} 拍：三极同开；回执满 {OVERLAP_HOLD_S:g} 秒后只关第一格，出口和第二格保持开')
                self._draw_matrix_canvas()
                return
        phase=self._timed_mix.index-1
        if not isinstance(target,DispenseCommand):
            self._open_loop_journal.step('simulated_applied' if self._timed_mix_mode=='仿真' else 'applied_confirmed',
                phase,self._active_electrode_ids(),self._open_loop_plan.positions_at(phase),at)
        self.open_loop_status_var.set(f'命令步 {phase}/{self._open_loop_plan.length-1} 已确认；'+
            '，'.join(f'{g}→{eid}' for g,eid in self._open_loop_plan.positions_at(phase).items())+'；不是视觉到达')
        if isinstance(self._open_loop_plan,GlobalPlan):
            self._zju_applied_ns=time.perf_counter_ns()
            targets=self._open_loop_plan.moved_at(phase)
            review='、'.join(map(str,sorted(targets.values()))) or ('六个已加样出口' if phase==0 else '本拍保持位置')
            advance='按定时继续（不验证到达）' if getattr(self._timed_mix,'clock_enabled',False) else '保持本拍，人工单步继续'
            if getattr(self._timed_mix,'visual_enabled',False):advance='保持当前电极，等待整拍视觉确认'
            self.open_loop_status_var.set(f'第 {phase}/{self._open_loop_plan.length-1} 拍命令已确认；待核对：{review}。'+advance)
        self._draw_matrix_canvas()

    def _open_loop_on_finish(self):
        self._sync_route_actions()
        if hasattr(self,'bench_letter_select'):self.bench_letter_select.config(state='readonly')
        if self._open_loop_journal is None:return
        self.open_loop_step_btn.config(text='步进' if self._operator_only or self._open_loop_running_kind==LAYOUT_KIND else '单步')
        if isinstance(self._open_loop_plan,GlobalPlan):self.open_loop_pause_btn.config(text='暂停')
        self.zju_manual_confirm_btn.pack_forget()
        status='state_unknown' if self.hardware_state_uncertain else 'command_sequence_complete' if self._timed_mix.complete else 'stopped'
        if status=='command_sequence_complete' and getattr(self._timed_mix,'visual_enabled',False):
            status='visual_terminal_confirmed'
        journal=self._open_loop_journal
        self._open_loop_journal=None
        try:
            journal.finish(status,self._active_electrode_ids())
        except OSError as exc:
            self.open_loop_status_var.set(f'已停止，日志未完整封存：{exc}')
            self.log(f'开环日志封存失败：{exc}')
            return
        if journal.error:
            self.open_loop_status_var.set(f'已停止，日志不完整：{journal.error}')
            return
        self.open_loop_status_var.set('视觉核对终拍全部到位，保持末拍电极' if status=='visual_terminal_confirmed' else
            '电极序列执行完毕，未验证液滴到达' if status=='command_sequence_complete' else
            '电极状态未知，请核查并释放' if status=='state_unknown' else '已停止，保持最后确认电极')

    def _release_open_loop_hardware(self):
        if not self._open_loop_release_required:return True
        if not self.is_connected:
            self.hardware_state_uncertain=True
            self.log('开环释放未确认：串口已断开；请独立核查物理输出')
            return False
        if not self.electrode_transactions.all_off():
            self.hardware_state_uncertain=True;self.hardware_auto_owned=True
            self.log('开环释放ALL_OFF未确认，状态未知；持续导通故障仍需独立隔离')
            return False
        self._open_loop_release_required=False
        self.hardware_state_uncertain=False;self.hardware_auto_owned=False
        self._clear_local_electrode_display()
        return True

    def _draw_open_loop_overlay(self):
        plan=self._open_loop_plan
        if isinstance(plan,GlobalPlan):
            seq=self._timed_mix
            if getattr(plan,'run_outlets',None) is not None:
                for eid in plan.positions_at(plan.length-1).values():
                    self._draw_cell(cell_from_electrode_id(eid),fill='',outline=self.colors['target_edge'],width=1)
            if self._timed_mix_owned and isinstance(getattr(seq,'pending',None),CheckpointHold):return
            same_run=getattr(seq,'plan',None) is plan and (self._timed_mix_owned or seq.complete)
            idx=(seq.index if getattr(seq,'transfer_ack_at',None) is not None else max(0,seq.index-1)) if same_run else 0
            for eid in plan.positions_at(idx).values():
                self._draw_cell(cell_from_electrode_id(eid),fill='',outline=self.colors['target_edge'],width=2)
            return
        if plan is not None:
            routes=plan.routes.items()
        elif self._open_loop_edit_active():
            routes=((g['group_id'],tuple(g['ring'])) for g in self.open_loop_groups)
        else:return
        for i,(group,route) in enumerate(routes):
            color=self.multi_droplet_colors[i%len(self.multi_droplet_colors)]
            unique=list(dict.fromkeys(route))
            cells=[cell_from_electrode_id(eid) for eid in unique]
            for cell in cells:self._draw_cell(cell,fill='',outline=color,width=2)
            # Show a complete representative lap plus the explicit final dock.
            is_ring=self.open_loop_kind_var.get()=='多组四宫格' and len(cells)==4
            if len(cells)>1:self._draw_path_arrow(cells+cells[:1] if is_ring else cells,color)
            if plan is not None:
                end=cell_from_electrode_id(route[-1])
                if is_ring and route[-1]!=route[0]:
                    prefix=cells[:unique.index(route[-1])+1]
                    self._draw_path_arrow(prefix,self.colors['text'])
                self._draw_cell(end,fill='',outline=self.colors['text'],width=3)
                self._draw_cell_text(end,group+'终',fill=self.colors['text'])
            if cells:self._draw_cell_text(cells[0],group,fill=color)
        if self._timed_mix_owned and self._timed_mix_kind=='open_loop' and self._timed_mix.index:
            for group,eid in plan.positions_at(self._timed_mix.index-1).items():
                self._draw_cell_text(cell_from_electrode_id(eid),group,fill=self.colors['text'])
