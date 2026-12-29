"""Read-only core-origin preview. This panel has no actuator or task-plan handle."""
import time
import tkinter as tk
from tkinter import ttk

from dmf.layout import CORE_CELLS, SIDE_RESERVOIR_SMALL, cell_from_electrode_id as cell, electrode_id
from dmf.planning.astar import AStarPlanner
from dmf.vision.live_array_sites import AGE_NS, CLEAR, PRESENT, Window
from .status_display import StatusDisplay
from .timed_mixing import reminder_ids


CORE_IDS=frozenset(range(1,401))


def preview_path(stable, source, goal):
    if source not in CORE_IDS or goal not in CORE_IDS or source==goal:
        raise ValueError('起终点须为不同的核心电极（1–400）')
    if stable.get(source)!=PRESENT:
        raise ValueError('该起点没有连续五帧的独立主体位置证据')
    if stable.get(goal)!=CLEAR:
        raise ValueError('目标没有连续五帧的空格观测')
    blocked={cell(i) for i in reminder_ids()}
    guards=[cell(i) for i in CORE_IDS if i!=source and stable.get(i)!=CLEAR]
    guards.extend(SIDE_RESERVOIR_SMALL)
    for r,c in guards:
        blocked.update((r+dr,c+dc) for dr in (-1,0,1) for dc in (-1,0,1))
    route=AStarPlanner(valid_cells=CORE_CELLS).plan(cell(source),cell(goal),blocked)
    if not route:raise ValueError('避开其它液滴、待确认区域、故障和出口后没有可用路线')
    return [electrode_id(*p) for p in route]


class CorePositionPreview:
    def __init__(self,root,packet_now,on_close):
        self.packet_now=packet_now;self.evidence=Window()
        self.opened=time.perf_counter_ns();self.route_state=None
        self.win=w=tk.Toplevel(root);w.title('阵列液滴起点 · 只读试算')
        self.status=tk.StringVar(w,value='等待当前相机的连续原帧')
        self.result=tk.StringVar(w,value='仅试算，不接管字形任务，不发送电极命令。')
        self.source=tk.StringVar(w);self.goal=tk.StringVar(w)
        box=ttk.Frame(w,padding=10);box.pack(fill='both',expand=True)
        StatusDisplay(box,self.status,3).pack(fill='x')
        row=ttk.Frame(box);row.pack(anchor='w',pady=4)
        for name,var in (('起点电极',self.source),('目标电极',self.goal)):
            ttk.Label(row,text=name).pack(side='left')
            ttk.Entry(row,textvariable=var,width=6).pack(side='left',padx=(2,6))
            var.trace_add('write',self.invalidate)
        ttk.Button(row,text='试算路线',command=self.plan).pack(side='left')
        StatusDisplay(box,self.result,3).pack(fill='x')
        w.minsize(460,1);w.protocol('WM_DELETE_WINDOW',on_close)

    def invalidate(self,*_):
        if self.route_state is not None:
            self.route_state=None;self.result.set('上次试算已失效，请按当前画面重新试算')

    def current(self,now):
        packet=self.packet_now()
        t=getattr(packet,'timing',None)
        if (t is None or not self.evidence.valid(now)
                or t.receive_perf_counter_ns is None or not 0<=now-t.receive_perf_counter_ns<=AGE_NS
                or (packet.video_id,t.capture_epoch)!=self.evidence.rows[-1][1]):
            return {}
        return self.evidence.stable()

    def refresh(self,now):
        stable=self.current(now)
        if self.route_state is not None and self.route_state!=stable:self.invalidate()
        seen=sorted(k for k,v in stable.items() if v==PRESENT)
        msg=('稳定位置（按电极，不是液滴编号）：'+('、'.join(map(str,seen)) or '暂无')
             if stable else '观测不足或已过期，不能选起点')
        if self.status.get()!=msg:self.status.set(msg)

    def plan(self):
        stable=self.current(time.perf_counter_ns());self.route_state=None
        try:
            if not stable:raise ValueError('请等待当前相机的连续有效观测')
            route=preview_path(stable,int(self.source.get()),int(self.goal.get()))
        except ValueError as exc:self.result.set('未生成路线：'+str(exc));return
        self.route_state=stable
        self.result.set(f'只读快照 · SDK 帧 {self.evidence.rows[-1][2]}：'+' → '.join(map(str,route)))
