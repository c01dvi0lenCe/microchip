import inspect
import json
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import main
from main import STM32MatrixController
from dmf.layout import LAYOUT_CELLS, CORNER_RESERVOIRS, RESERVOIR_CELLS, cell_from_electrode_id


class OperatorProfileTests(unittest.TestCase):
    def setUp(self):
        self.assertIn('operator_only',inspect.signature(STM32MatrixController).parameters,
                      'Real-only operator profile is missing')
        self.root=tk.Tk();self.root.withdraw()
        with patch('app_controller.SimulatedCamera') as camera,patch('app_controller.SimulatedDroplet') as drop:
            self.app=STM32MatrixController(self.root,operator_only=True)
            camera.assert_not_called();drop.assert_not_called()
        self.root.update_idletasks()

    def tearDown(self):
        if hasattr(self,'app'):self.app.on_close()

    def choose_task(self,name):
        self.app.open_loop_kind_combo.set(name)
        self.app.open_loop_kind_combo.event_generate('<<ComboboxSelected>>')

    def click(self,eid,*,manual=False):
        a=self.app
        canvas=a.manual_canvas if manual else a.path_canvas
        with patch.object(a,'_canvas_to_cell',return_value=cell_from_electrode_id(eid)):
            a.on_matrix_click(SimpleNamespace(widget=canvas,x=0,y=0,state=0),manual=manual)

    def test_main_explicitly_selects_operator_profile(self):
        with patch.object(main.tk,'Tk') as root,patch.object(main,'STM32MatrixController') as build:
            main.main();build.assert_called_once_with(root.return_value,operator_only=True)

    def test_readonly_refresh_does_not_resize_operator_controls_or_preview(self):
        a=self.app
        self.root.attributes('-alpha',0);self.root.deiconify()
        for page,controls in ((0,(a.manual_matrix_card,a.manual_canvas)),(1,(a.bench_step_btn,a.path_canvas))):
            a.main_notebook.select(page)
            self.root.update();self.root.update()
            widgets=(*controls,a.camera_label,a.btn_camera_record)
            self.assertTrue(all(w.winfo_ismapped() for w in widgets))
            def layout():
                self.root.update_idletasks()
                return [(w.winfo_rootx(),w.winfo_rooty(),w.winfo_width(),w.winfo_height()) for w in widgets]
            before=layout()
            for message in ('待确认','实时只读：覆盖但跨格 '+('、'.join(map(str,range(1,51)))),''):
                a.open_loop_live_status_var.set(message)
                a.open_loop_status_var.set(message)
                a.vision_status_var.set(message)
                self.assertEqual(layout(),before)

    def test_letter_popup_controls_stay_put_when_pool_and_site_text_wraps(self):
        from controllers.live_letter_preview import LiveObserver
        observer=LiveObserver(self.app)
        try:
            observer.open('ZJU',True)
            observer.win.attributes('-alpha',0)
            def layout():
                self.root.update_idletasks()
                return [(w.winfo_rootx(),w.winfo_rooty(),w.winfo_width(),w.winfo_height())
                        for w in (observer.win,observer.plan_btn,observer.canvas)]
            self.root.update();self.root.update()
            self.assertGreater(observer.plan_btn.winfo_height(),1)
            before=layout()
            for var in (observer.pool_label,observer.stage_label,observer.info):
                var.set('实时只读：'+'、'.join(str(n) for n in range(1,51)))
                self.assertEqual(layout(),before)
            self.assertEqual(observer.k,0)
        finally:observer.shutdown()

    def test_fixed_status_keeps_overflow_readable_and_unbinds_on_close(self):
        from controllers.status_display import StatusDisplay
        value=tk.StringVar(self.root)
        popup=tk.Toplevel(self.root);popup.attributes('-alpha',0);popup.geometry('280x80')
        try:
            status=StatusDisplay(popup,value,lines=2);status.pack(fill='x')
            self.root.update()
            message='\n'.join(f'位置 {i}' for i in range(50))
            value.set(message)
            self.root.update_idletasks()
            self.assertEqual(status.get('1.0','end-1c'),message)
            self.assertEqual(status.cget('state'),'disabled')
            status.yview_moveto(1)
            self.assertGreater(status.yview()[0],0.5)
            value.set(message)
            self.assertGreater(status.yview()[0],0.5)
        finally:popup.destroy()
        self.assertFalse(value.trace_info())

    def test_no_simulated_objects_callbacks_or_mode_switch(self):
        self.assertIsNone(self.app.sim_camera)
        self.assertIsNone(self.app.sim_droplet)
        self.assertEqual(self.app.sim_droplets,[])
        self.assertIsNone(self.app.manual_after_id)
        self.assertEqual(self.app.mode_var.get(),'实物')
        self.assertEqual(tuple(self.app.mode_combobox['values']),('实物',))
        row=self.app.mode_combobox.master
        self.assertFalse(self.app.mode_combobox.winfo_manager())
        self.assertFalse(any(w.winfo_class()=='Label' and w.cget('text')=='运行模式' for w in row.pack_slaves()))
        self.assertTrue(self.app.btn_connect.winfo_manager() and self.app.btn_reset.winfo_manager())
        self.assertFalse(self.app.is_connected)
        self.assertIsNone(self.app.latest_camera_frame_bgr)

    def test_plans_only_on_planning_page_and_cycle_unavailable(self):
        manual,auto=self.app.main_notebook.tabs()
        widget=self.app.open_loop_controls_frame
        parents=[]
        while widget is not None:
            parents.append(str(widget));widget=getattr(widget,'master',None)
        self.assertIn(auto,parents);self.assertNotIn(manual,parents)
        self.assertEqual([self.app.main_notebook.tab(t,'text') for t in (manual,auto)],['手动电极','路径规划'])
        self.assertEqual(self.root.nametowidget(manual).winfo_children(),[self.app.manual_matrix_card])
        self.assertFalse(hasattr(self.app,'single_cycle_button'))
        with patch.object(self.app.electrode_transactions,'apply_changes') as send:
            self.assertFalse(self.app.start_single_electrode_cycle())
            send.assert_not_called()
        self.assertEqual(str(self.app.visual_start_button['state']),'disabled')
        self.assertIn('未就绪',self.app.visual_status_var.get())
        self.assertFalse(hasattr(self.app,'experiment_page'))

    def test_planning_page_only_starts_visible_layout(self):
        a=self.app
        self.assertFalse(hasattr(a,'bench_letter_var'))
        self.assertEqual(a.layout_desk.start_btn.cget('text'),'开始视觉执行')
        desk=a.layout_desk
        from controllers.bench_layout_desk import MANUAL
        desk.mode.set(MANUAL)
        with patch.object(desk,'start') as start,patch.object(desk,'step') as step,patch.object(a,'resume_zju_checkpoint') as restore:
            a._bench_letter_action('checkpoint')
            restore.assert_not_called()
            self.assertTrue(desk.start_btn.instate(['disabled']))
            desk.plan=object();desk.detecting=True;desk.sync_actions()
            a.bench_step_btn.invoke();step.assert_called_once()
            start.assert_not_called()
            self.assertTrue(desk.start_btn.instate(['disabled']))
            from controllers.bench_layout_desk import CLOCK,VISION
            desk.mode.set(CLOCK)
            self.assertTrue(a.bench_step_btn.instate(['disabled']))
            a.layout_desk.start_btn.invoke()
            start.assert_called_once()
            desk.mode.set(VISION)
            self.assertTrue(a.bench_step_btn.instate(['disabled']))
            self.assertEqual(desk.start_btn.cget('text'),'开始视觉执行')
            desk.plan=None
        self.assertEqual(a.open_loop_kind_combo.get(),'视觉路径规划')
        self.assertFalse(a.zju_checkpoint_btn.winfo_manager())
        self.assertFalse(a.zju_review_btn.winfo_manager())
        self.assertEqual(a.open_loop_step_btn,a.bench_step_btn)

    def test_operator_headings_omit_explanatory_parentheses_but_keep_readiness(self):
        self.assertEqual(self.app.open_loop_controls_frame.cget('text'),'路径执行')
        self.assertEqual(self.app.visual_start_button.cget('text'),'启动视觉闭环')
        self.assertEqual(str(self.app.visual_start_button['state']),'disabled')
        self.assertIn('未就绪',self.app.visual_status_var.get())

    def test_planning_route_picking_never_switches_electrodes(self):
        self.choose_task('规划移动路径')
        for role,eid in [('起点',190),('终点',192)]:
            self.app.open_loop_pick_var.set(role)
            with patch.object(self.app,'manual_toggle_electrode') as toggle:
                self.click(eid)
                toggle.assert_not_called()
        with patch.object(self.app,'manual_toggle_electrode') as toggle:
            self.click(193,manual=True)
            toggle.assert_called_once()
        self.assertEqual(self.app.start_cell,cell_from_electrode_id(190))
        self.assertEqual(self.app.goal_cell,cell_from_electrode_id(192))
        self.assertEqual(self.app._active_electrode_ids(),set())
        plan=self.app.precheck_open_loop()
        self.assertEqual(plan.routes['移动'],(190,191,192))
        self.app.open_loop_pick_var.set('障碍')
        self.click(191)
        self.assertNotIn(191,self.app.precheck_open_loop().routes['移动'])
        self.click(191)
        self.assertEqual(self.app.precheck_open_loop().routes['移动'],(190,191,192))

    def test_four_cell_selected_only_in_its_planning_editor(self):
        a=self.app
        self.choose_task('多组四宫格')
        with patch.object(a.electrode_transactions,'apply_changes') as send:
            self.click(190)
            self.assertIsNone(a.precheck_open_loop())
            self.click(211)
            g=dict(a.open_loop_groups[0])
            self.assertEqual((g['start'],g['ring'],g['target']),(190,[190,191,211,210],211))
            self.assertIsNotNone(a.precheck_open_loop())
            self.choose_task('视觉路径规划')
            self.click(123)
            self.assertIn(123,a.layout_desk.goals)
            self.assertEqual(a.open_loop_groups[0],g)
            self.assertIsNone(a._open_loop_plan)
            self.choose_task('开环路径规划')
            with patch.object(a,'_draw_path_arrow') as arrow:
                self.click(124)
                arrow.assert_not_called()
            self.assertFalse(a.route_cycles_field.winfo_manager())
            self.choose_task('多组四宫格')
            self.assertTrue(a.route_cycles_field.winfo_manager())
            self.assertEqual(a.open_loop_groups[0],g)
            send.assert_not_called()

    def test_route_toggle_undo_and_clear_preserve_real_state(self):
        a=self.app
        a.main_notebook.select(1);self.choose_task('开环路径规划')
        def pick(role,eid):
            a.open_loop_pick_var.set(role);self.click(eid)
        reminders=set(a.hardware_reminder_ids)
        with patch.object(a.electrode_transactions,'apply_changes') as send:
            pick('起点',190);pick('起点',190);self.assertIsNone(a.start_cell)
            a.on_undo_shortcut();self.assertEqual(a.start_cell,cell_from_electrode_id(190))
            pick('终点',192);pick('终点',192);self.assertIsNone(a.goal_cell)
            a.on_undo_shortcut();pick('障碍',191)
            route=a.precheck_open_loop().routes['移动']
            self.assertNotIn(191,route)
            history=len(a._route_history);pick('障碍',192)
            self.assertEqual(len(a._route_history),history)
            a.route_clear_btn.invoke()
            self.assertEqual((a.start_cell,a.goal_cell,a.obstacle_cells,a._open_loop_plan),(None,None,set(),None))
            a.route_clear_btn.invoke()
            # Exercise Tk's actual key binding, not only the handler.
            self.root.attributes('-alpha',0);self.root.deiconify();self.root.update()
            a.path_canvas.focus_force();a.path_canvas.event_generate('<Control-z>');self.root.update()
            self.assertEqual(a._open_loop_plan.routes['移动'],route)
            self.assertEqual(a.obstacle_cells,{cell_from_electrode_id(191)})
            self.assertEqual(a.hardware_reminder_ids,reminders)
            send.assert_not_called()

    def test_route_undo_scope_and_running_lock(self):
        a=self.app;a.main_notebook.select(1);self.choose_task('开环路径规划')
        self.click(190);start=a.start_cell
        a.main_notebook.select(0);a.on_undo_shortcut()
        a.main_notebook.select(1);self.choose_task('视觉路径规划');a.on_undo_shortcut()
        self.choose_task('开环路径规划')
        entry=tk.Entry(self.root)
        try:a.on_undo_shortcut(SimpleNamespace(widget=entry))
        finally:entry.destroy()
        self.assertEqual(a.start_cell,start)
        with patch.object(a,'_timed_mix_owned',True):
            a.on_undo_shortcut();a.route_clear_btn.invoke();self.click(191)
        self.assertEqual(a.start_cell,start)
        self.assertEqual(len(a._route_history),1)
        a.on_undo_shortcut();self.assertIsNone(a.start_cell)

    def test_multidrop_open_loop_uses_clicked_pairs_without_vision(self):
        a=self.app;a.main_notebook.select(1);self.choose_task('开环路径规划')
        with patch.object(a.layout_desk,'snapshot',side_effect=AssertionError('open loop must not use camera')),patch.object(
                a.electrode_transactions,'apply_changes') as send:
            for role,ids in [('起点',(101,261)),('终点',(104,264))]:
                a.open_loop_pick_var.set(role)
                for i in ids:self.click(i)
            p=a.precheck_open_loop()
            self.assertEqual(p.positions_at(0),{'D1':101,'D2':261})
            self.assertEqual(p.positions_at(1),{'D1':102,'D2':262})
            self.assertEqual(p.positions_at(p.length-1),{'D1':104,'D2':264})
            self.click(104)
            self.assertIsNone(a.precheck_open_loop())
            self.assertIn('D1',a.open_loop_status_var.get())
            a.on_undo_shortcut();self.assertEqual(a.precheck_open_loop().routes,p.routes)
            a.route_clear_btn.invoke();a.on_undo_shortcut()
            self.assertEqual(a._open_loop_plan.routes,p.routes)
            send.assert_not_called()

    def test_visual_review_button_guides_setup_without_starting_electrodes(self):
        a=self.app;a.main_notebook.select(1);self.root.update_idletasks()
        desk=a.layout_desk
        with patch.object(a,'start_open_loop') as start,patch.object(a,'_watch_letter'),patch.object(
                a.electrode_transactions,'apply_changes') as send:
            desk.start_btn.invoke();self.assertIn('预览',a.open_loop_status_var.get())
            a.camera_running=True;a._latest_camera_packet=SimpleNamespace()
            try:
                desk.start_btn.invoke();self.assertTrue(desk.detecting)
                desk.start_btn.invoke();self.assertIn('目标',a.open_loop_status_var.get())
                desk.goals={101}
                with patch.object(desk,'build') as build:
                    desk.start_btn.invoke();build.assert_called_once()
                desk.plan=object()
                with patch.object(desk,'checked',side_effect=ValueError('起点过期')):
                    desk.start_btn.invoke();self.assertFalse(desk.shadow_active)
                with patch.object(desk,'checked'):
                    desk.start_btn.invoke();self.assertFalse(desk.shadow_active)
                start.assert_called_once_with(manual=False,visual=True);send.assert_not_called()
            finally:
                a.camera_running=False;a._latest_camera_packet=None;desk.invalidate()

    def test_route_status_uses_right_column_without_resizing_canvas(self):
        a=self.app;a.main_notebook.select(1);self.choose_task('开环路径规划')
        self.root.attributes('-alpha',0);self.root.geometry('1180x760');self.root.deiconify();self.root.update()
        from controllers.status_display import StatusDisplay
        info=next(w for f in a.open_loop_controls_frame.winfo_children() for w in f.winfo_children()
                  if isinstance(w,StatusDisplay) and w._variable is a.route_info)
        self.assertGreaterEqual(info.winfo_rootx(),a.route_commands.winfo_rootx()+a.route_commands.winfo_width())
        self.assertGreater(info.winfo_width(),50)
        height=a.path_canvas.winfo_height()
        a.route_info.set('　'.join(f'D{i}：101 → 104' for i in range(50)))
        self.root.update_idletasks();self.assertEqual(a.path_canvas.winfo_height(),height)
        self.assertGreaterEqual(height,300)

    def test_idle_canvas_switch_only_changes_clicked_electrode(self):
        a=self.app;a.main_notebook.select(1);self.choose_task('开环路径规划')
        a.is_connected=True
        try:
            a.electrode_event_stream.emit(dict(event='all_off_confirmed'))
            a.electrode_event_stream.emit(dict(event='applied',changes={190:1}));a.update_ui_only(190,1)
            changes=[]
            def ack(delta):
                changes.append(dict(delta));a.electrode_event_stream.emit(dict(event='applied',changes=delta))
                return SimpleNamespace(applied=True,sequence=len(changes))
            with patch.object(a.electrode_transactions,'apply_changes',side_effect=ack):
                a.planning_manual_btn.invoke();self.click(191)
                self.assertEqual(a._active_electrode_ids(),{190,191})
                self.click(191);self.assertEqual(a._active_electrode_ids(),{190})
                self.click(91);self.assertEqual(changes,[{191:1},{191:0}])
                self.assertFalse(a._route_pairs)
                with patch.object(a.layout_desk,'shadow_active',True):
                    self.click(192);self.assertEqual(len(changes),2)
                self.assertFalse(a.planning_manual_var.get())
                self.click(193);a.route_clear_btn.invoke();a.on_undo_shortcut()
                self.assertEqual(a._active_electrode_ids(),{190});self.assertEqual(len(changes),2)
                self.click(191,manual=True);self.assertEqual(changes[-1],{191:1})
        finally:a.is_connected=False

    def test_operator_rejects_simulation_and_legacy_auto_entry(self):
        self.app.mode_var.set('仿真');self.app.on_mode_changed()
        self.assertEqual(self.app.mode_var.get(),'实物')
        self.assertFalse(self.app.is_simulation_mode())
        with patch.object(self.app,'_auto_loop') as loop:
            self.app.start_auto_control();loop.assert_not_called()
        self.assertFalse(self.app.auto_running)

    def test_shared_layout_geometry_not_redesigned(self):
        legacy_root=tk.Tk();legacy_root.withdraw();legacy=STM32MatrixController(legacy_root)
        try:
            self.assertEqual(set(self.app.buttons),set(legacy.buttons))
            self.assertEqual(len(self.app.buttons),420)
            for a in (self.app,legacy):
                a.matrix_canvas=a.manual_canvas
            with patch.object(self.app.manual_canvas,'winfo_width',return_value=650), \
                    patch.object(self.app.manual_canvas,'winfo_height',return_value=600), \
                    patch.object(legacy.manual_canvas,'winfo_width',return_value=650), \
                    patch.object(legacy.manual_canvas,'winfo_height',return_value=600):
                for cell in LAYOUT_CELLS:self.assertEqual(self.app._cell_rect(cell),legacy._cell_rect(cell))
                for cell in CORNER_RESERVOIRS:
                    self.assertEqual(self.app._corner_reservoir_polygon_points(cell),legacy._corner_reservoir_polygon_points(cell))
                for cell in RESERVOIR_CELLS:
                    self.assertEqual(self.app._reservoir_connector_rect(cell),legacy._reservoir_connector_rect(cell))
        finally:legacy.on_close()

    def test_incomplete_group_names_and_focuses_missing_fields(self):
        self.app.open_loop_kind_var.set('多组四宫格');self.app.on_open_loop_kind_changed()
        gid=self.app.open_loop_add_group()
        self.app.open_loop_groups[0].update(ring=[190,191,211,210],target=211)
        self.assertIsNone(self.app.precheck_open_loop())
        status=self.app.open_loop_status_var.get()
        self.assertIn(gid,status);self.assertIn('起点',status);self.assertNotIn('None',status)
        self.assertEqual(self.app._open_loop_selected,gid)
        self.assertEqual(self.app._active_electrode_ids(),set())

    def test_missing_group_focus_moves_from_other_selected_group(self):
        self.app.open_loop_kind_var.set('多组四宫格');self.app.on_open_loop_kind_changed()
        first=self.app.open_loop_add_group()
        self.app.open_loop_groups[0].update(ring=[190,191,211,210],target=211)
        self.app.open_loop_add_group()
        self.assertIsNone(self.app.precheck_open_loop())
        self.assertEqual(self.app.open_loop_tree.selection(),(first,))
        self.assertIn('G1未设置起点',self.app.open_loop_status_var.get())
        self.assertIn('G2未设置',self.app.open_loop_status_var.get())

    def test_operator_rejects_legacy_preset_before_mutating_task(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'legacy.json'
            legacy_root=tk.Tk();legacy_root.withdraw();legacy=STM32MatrixController(legacy_root)
            try:legacy.save_settings_preset(path)
            finally:legacy.on_close()
            self.assertFalse(self.app.load_settings_preset(path))
        self.assertEqual(self.app.mode_var.get(),'实物')
        self.assertIsNone(self.app.start_cell)

    def test_operator_cannot_enter_legacy_auto_loop_even_if_flag_set(self):
        self.app.auto_running=True
        with patch.object(self.app,'_move_auto_step') as advance:
            self.app._auto_loop();advance.assert_not_called()
        self.assertFalse(self.app.auto_running)

    def test_planner_callback_cannot_start_unvalidated_visual_control(self):
        with patch.object(self.app,'_prepare_operation_start') as prepare, \
                patch.object(self.app,'_begin_operation_metrics'),patch.object(self.app,'_auto_loop'):
            self.app._start_auto_with_planned([(9,9),(9,10)])
            prepare.assert_not_called()
        self.assertFalse(self.app.auto_running)

    def test_legacy_default_square_cannot_bypass_explicit_operator_tasks(self):
        self.app.is_connected=True
        try:
            with patch.object(self.app,'_timed_mix_tick') as tick:
                self.assertFalse(self.app.start_timed_mixing());tick.assert_not_called()
        finally:self.app.is_connected=False

    def test_operator_ignores_legacy_operation_ui_callback(self):
        self.app.operation_var.set(self.app.OP_MERGE)
        self.assertFalse(self.app.on_operation_changed())
        self.assertEqual(self.app.operation_var.get(),self.app.OP_MOVE)

    def test_old_visual_electrode_switch_cannot_bypass_profile(self):
        with patch.object(self.app,'_submit_auto_electrode_changes',return_value=True) as submit:
            self.assertFalse(self.app._set_auto_active_cells({(9,10)}))
            submit.assert_not_called()
        self.assertEqual(self.app._active_electrode_ids(),set())

    def test_group_editor_retains_usable_planning_canvas(self):
        self.app.main_notebook.select(1)
        self.choose_task('多组四宫格')
        self.root.attributes('-alpha',0);self.root.geometry('1180x760')
        self.root.deiconify();self.root.update();self.root.update_idletasks()
        self.assertFalse(self.app.open_loop_tree.winfo_ismapped())
        self.assertTrue(self.app.ring_row.winfo_ismapped())
        self.assertFalse(self.app._layout_box.winfo_ismapped())
        self.assertGreaterEqual(self.app.path_canvas.winfo_height(),300)

    def test_cannot_change_planning_task_during_readonly_or_output_task(self):
        a=self.app
        for owner,field in ((a.layout_desk,'shadow_active'),(a.layout_desk,'collector'),(a.layout_desk,'job'),(a,'_timed_mix_owned')):
            with patch.object(owner,field,True):
                self.choose_task('多组四宫格')
                self.assertEqual(a.planning_task_var.get(),'视觉路径规划')
                self.assertTrue(a._layout_editor_selected())

    def test_ordinary_route_buttons_choose_pacing_without_mode_selector(self):
        a=self.app
        for task in ('多组四宫格','规划移动路径'):
            self.choose_task(task)
            self.assertFalse(a._bench_letter_action('step'))
            self.assertFalse(a.open_loop_advance_combo.winfo_manager())
            self.assertEqual(a.open_loop_start_btn['state'],'normal')
            self.assertEqual(a.manual_step_btn['state'],'normal')
            with patch.object(a,'start_open_loop') as start:
                a._operator_route_action(a.start_open_loop);start.assert_called_once_with(manual=False)
                start.reset_mock();a._operator_route_action(a.step_open_loop);start.assert_called_once_with(manual=True)
            with patch.object(a,'_timed_mix_owned',True),patch.object(a,'_timed_mix_kind','open_loop'),patch.object(
                    a,'_open_loop_running_kind',a._planning_task,create=True),patch.object(a,'_timed_mix',SimpleNamespace(manual=False)):
                a._sync_route_actions();self.assertEqual(a.manual_step_btn['state'],'disabled')
                self.assertFalse(a._operator_route_action(a.step_open_loop))


class SimulatorProfileTests(unittest.TestCase):
    def test_independent_simulator_is_serial_inert_and_keeps_420_layout(self):
        root=tk.Tk();root.withdraw();app=STM32MatrixController(root,simulation_only=True)
        try:
            app.mode_var.set('实物');app.on_mode_changed()
            self.assertEqual(app.mode_var.get(),'仿真')
            self.assertTrue(app.is_simulation_mode())
            self.assertEqual(len(app.buttons),420)
            with patch.object(app,'_send_transaction_line') as send:
                app.toggle_connection();send.assert_not_called()
            self.assertFalse(app.is_connected)
            self.assertIsNotNone(app.sim_camera)
        finally:app.on_close()


if __name__=='__main__':unittest.main()
