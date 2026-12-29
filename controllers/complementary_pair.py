"""Synchronous, ACK-paced complementary pairs on the real manual canvas."""
import tkinter as tk
from tkinter import ttk

from dmf.layout import CORE_CELLS, RESERVOIR_CONNECTIONS, cell_from_electrode_id
from .open_loop_manual_controller import ManualTransaction


def adjacent(a,b):
    x,y=map(cell_from_electrode_id,(a,b))
    return ((x in CORE_CELLS and y in CORE_CELLS and abs(x[0]-y[0])+abs(x[1]-y[1])==1)
            or RESERVOIR_CONNECTIONS.get(x)==y or RESERVOIR_CONNECTIONS.get(y)==x)


class ComplementaryPair:
    FIRST,SECOND,OFF=1,2,0

    def __init__(self, pairs, ms, active=()):
        self.pairs=tuple(pairs)
        self.members={i for pair in self.pairs for i in pair}
        if not self.members or len(self.members)!=2*len(self.pairs) or not all(adjacent(a,b) for a,b in self.pairs):
            raise ValueError('请选择互不重复的相邻电极对')
        if type(ms) is not int or not 100<=ms<=60000:
            raise ValueError('每极导通时间须为 100–60000 整数毫秒')
        self.hold=ms/1000
        self.expected=set(active)
        self.other_active=self.expected-self.members
        if len(self.other_active)+len(self.pairs)>50:raise ValueError('导通数量超过 50 极上限')
        self.count=0
        self.deadline=0
        self.pending=None
        self.running=True
        self.stopping=self.complete=False
        self.manual_queue={}
        self.manual_inflight=None
        self.manual_seq=0

    def changes(self,phase):
        return {eid:int(side==phase) for pair in self.pairs for side,eid in enumerate(pair,1)}

    def request_stop(self):
        self.stopping=True
        self.manual_queue.clear()

    def stop(self):
        self.running=False
        self.manual_queue.clear()

    def next_request(self,now):
        if not self.running or self.pending is not None or (not self.stopping and now<self.deadline):
            return None
        self.pending=self.OFF if self.stopping else (self.FIRST,self.SECOND)[self.count%2]
        return self.pending

    def applied(self,phase,at):
        if self.pending is None or phase!=self.pending:
            raise ValueError('互补事务回执与请求不符')
        self.pending=None
        self.expected=self.other_active | {i for i,v in self.changes(phase).items() if v}
        if phase==self.OFF:
            self.complete=self.running
            self.running=False
        else:
            self.count+=1
            self.deadline=at+self.hold

    def enqueue(self,i,faults):
        if (not self.running or self.stopping or i in self.members or i in self.manual_queue
                or i==self.manual_inflight or len(self.manual_queue)>=64):
            return False
        on=i not in self.other_active
        if on and i in faults:return False
        if on:
            projected=len(self.other_active)+len(self.pairs)+sum(1 if v else -1 for v in self.manual_queue.values())
            if self.manual_inflight is not None:projected+=(-1 if self.manual_inflight in self.other_active else 1)
            if projected>=50:return False
        self.manual_queue[i]=int(on)
        return True

    def next_manual(self,faults):
        while self.manual_queue and self.running and not self.stopping:
            i=next(iter(self.manual_queue));on=self.manual_queue.pop(i)
            if on and (i in faults or len(self.other_active)+len(self.pairs)>=50):continue
            self.manual_inflight=i;self.manual_seq+=1
            return ManualTransaction(self.manual_seq,((i,on),))
        return None

    def manual_applied(self,changes):
        for i,on in changes.items():
            if i!=self.manual_inflight or i in self.members:raise ValueError('手动事务不匹配')
            for ids in (self.expected,self.other_active):
                if on:ids.add(i)
                else:ids.discard(i)
        self.manual_inflight=None


class PairControls:
    # Green and red remain reserved for activation and hardware warnings.
    PENDING = ("#FFE38A", "#C48600")
    PALETTE = (
        ("#B9DBFF", "#2067BD"),
        ("#E0CEFF", "#7946B5"),
        ("#B4E9F4", "#007D9B"),
        ("#F6CBE7", "#A63A84"),
    )

    def __init__(self,app,card):
        self.app=app
        self.pairs=[];self.first=None
        box=ttk.LabelFrame(card,text='相邻电极互补');box.pack(fill='x',padx=8,pady=(0,4))
        row=ttk.Frame(box);row.pack(anchor='w')
        self.selecting=tk.BooleanVar(row,value=False)
        self.pick=ttk.Checkbutton(row,text='画布配对',variable=self.selecting,command=self.selection_changed)
        self.pick.pack(side='left')
        self.clear=ttk.Button(row,text='清除配对',width=8,command=self.clear_pairs);self.clear.pack(side='left')
        ttk.Label(row,text='每极/ms').pack(side='left',padx=(8,2))
        self.ms=tk.StringVar(row,value='250')
        self.entry=ttk.Spinbox(row,width=7,textvariable=self.ms,from_=100,to=60000,increment=10)
        self.entry.pack(side='left')
        self.button=ttk.Button(row,text='开启互补',command=self.toggle,width=9)
        self.button.pack(side='left',padx=5)
        self.status=tk.StringVar(box,value='未选配对')
        ttk.Label(box,textvariable=self.status,anchor='w').pack(fill='x',padx=5)

    def selection_changed(self):
        self.first=None
        self.status.set(f'已配对 {len(self.pairs)} 组'+(' · 点两个相邻格配对' if self.selecting.get() else ''))
        self.app._draw_matrix_canvas()

    def clear_pairs(self):
        if self.app._timed_mix_owned:return
        self.pairs.clear();self.selection_changed()

    def select_cell(self,i):
        if not self.selecting.get():return False
        if self.app._timed_mix_owned:return True
        for pair in self.pairs:
            if i in pair:
                self.pairs.remove(pair);self.selection_changed();return True
        if i in self.app.hardware_reminder_ids:self.status.set('故障或保护格不可选');return True
        if i==self.first:self.selection_changed();return True
        if self.first is None:
            self.first=i;self.status.set(f'已配对 {len(self.pairs)} 组 · 已选第一格，请点相邻格')
        elif adjacent(self.first,i):
            self.pairs.append((self.first,i));self.selection_changed()
        else:self.status.set('两格不相邻，请重新点第二格')
        return True

    def draw(self):
        a = self.app
        marked = set()

        def mark(eid, colors):
            if eid in a.hardware_reminder_ids:
                return
            fill, edge = colors
            if a.buttons[eid]["state"] == 1:
                fill = ""  # Keep the command layer visible under the pairing outline.
            a._draw_cell(cell_from_electrode_id(eid), fill=fill, outline=edge, width=3)
            marked.add(eid)

        for k, (first, second) in enumerate(self.pairs):
            colors = self.PALETTE[k % len(self.PALETTE)]
            mark(first, colors)
            mark(second, colors)
            if first in marked and second in marked:
                x, y = a._cell_center_on_canvas(cell_from_electrode_id(first))
                u, v = a._cell_center_on_canvas(cell_from_electrode_id(second))
                a.matrix_canvas.create_line(
                    x*.62+u*.38, y*.62+v*.38, x*.38+u*.62, y*.38+v*.62,
                    fill=colors[1], width=4,
                )
        if self.first is not None:
            mark(self.first, self.PENDING)
        return marked

    def lock(self,active):
        for widget in (self.entry,self.pick,self.clear):widget.configure(state='disabled' if active else 'normal')
        self.button.configure(text='停止互补' if active else '开启互补')

    def toggle(self):
        a=self.app
        if a._timed_mix_owned and a._timed_mix_kind=='pair_cycle':
            a.stop_timed_mixing();return
        try:
            if (a.is_simulation_mode() or not a.is_connected or a.hardware_state_uncertain
                    or a.hardware_auto_owned or a._idle_switch_blocked() or a.planning_jobs.is_active
                    or a._timed_mix_worker is not None or a._timed_mix_owned):
                raise ValueError('请先连接串口，确认电极状态并结束其他任务')
            if self.first is not None:raise ValueError('最后一组还缺第二格')
            try:ms=int(self.ms.get())
            except ValueError:raise ValueError('请输入整数毫秒') from None
            seq=ComplementaryPair(self.pairs,ms,a._active_electrode_ids())
            if seq.members & a.hardware_reminder_ids:raise ValueError('选中了故障或保护电极')
            reason=a._open_loop_state_rejection(seq.expected)
            if reason:raise ValueError(reason)
        except ValueError as exc:
            self.status.set(f'未启动：{exc}');return False
        a.layout_desk.invalidate();a.layout_desk.generation+=1
        if a.layout_desk.window:a.layout_desk.window.rows.clear()
        a._timed_mix=seq;a._timed_mix_kind='pair_cycle';a._timed_mix_mode=a.mode_var.get()
        a._timed_mix_owned=True
        a._timed_mix_release_requested=a._timed_mix_disconnect_requested=False
        self.selecting.set(False);self.lock(True)
        a.log(f'开启互补：{seq.pairs}，每极 {ms} ms')
        a._timed_mix_tick()
        return True
