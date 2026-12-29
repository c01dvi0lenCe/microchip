"""Fixed six-reservoir ZJU schedule, consumed only by operator-paced transactions."""
import json
import csv
from collections import Counter
from dataclasses import dataclass
from itertools import combinations, groupby
from pathlib import Path

from dmf.layout import RESERVOIR_CONNECTIONS, cell_from_electrode_id as cell, electrode_id, in_pull_risk_zone
from .open_loop_sequence import OpenLoopPlan, TimedPlanSequence
from .timed_mixing import reminder_ids

KIND = 'ZJU 全局单步'
POOLS = frozenset({402,404,408,412,414,416})
PRESETS = Path(__file__).resolve().parents[1]/'presets'
THROATS = {s:electrode_id(*RESERVOIR_CONNECTIONS[cell(s)]) for s in POOLS}
FIRST = {s:electrode_id(*RESERVOIR_CONNECTIONS[cell(t)]) for s,t in THROATS.items()}
SECOND = {s:electrode_id(*(2*a-b for a,b in zip(cell(f),cell(THROATS[s])))) for s,f in FIRST.items()}
HOLD_ONLY = frozenset(THROATS.values())
OVERLAP_HOLD_S = 1.0
BENCH_LIMITS = (50,50)  # Operator caps, not a measured hardware rating.
BENCH_ROUTES = PRESETS/'global_step/zju_six_outlets_held_straight.json'
TARGET_OFFSET = (-2,-1)  # Relative to the frozen simulation, not the previous bench fixture.
DISPENSE_RULE = 'six_held_outlets_two_straight_release_first_only_v8'


def bench_target_cells(cells):
    """Translate the physical pattern only; the simulation reference stays unchanged."""
    dr,dc=TARGET_OFFSET
    translated = [(row + dr, col + dc) for row, col in cells]
    if any(not (0 <= row < 20 and 0 <= col < 20) for row, col in translated):
        raise ValueError('ZJU 平移后超出核心阵列')
    return translated


@dataclass(frozen=True)
class DispenseCommand:
    phase: int
    active: frozenset
    restoring: bool


@dataclass(frozen=True)
class ResumeHold:
    phase: int
    active: frozenset


@dataclass(frozen=True)
class CheckpointHold:
    phase: int
    active: frozenset
    stretched: bool

    @classmethod
    def from_plan(cls, plan, phase, stretched):
        if type(phase) is not int or not 1 <= phase < plan.length-1 or type(stretched) is not bool:
            raise ValueError('请选择可续做的当前拍，不是下一拍')
        stages=plan.electrical_stages(phase)
        if stretched and len(stages)!=2:
            raise ValueError('本拍没有待收尾的拉伸阶段')
        return cls(phase,stages[0 if stretched else -1][2],stretched)

    def validate_baseline(self, baseline):
        if baseline and baseline != self.active:
            raise ValueError(f'回执与所选阶段不符：缺开 {sorted(self.active-baseline)}，'
                             f'多开 {sorted(baseline-self.active)}；未改变电极')


class ZjuSequence(TimedPlanSequence):
    """An operator releases one global phase. Only first-pad release is timed."""
    def __init__(self,plan,dwell_s):
        super().__init__(plan,dwell_s,manual=True)
        self.transfer_ack_at=None
        self.suspended=False
        self.operator_next=None
        self.manual_trim=False

    def begin_checkpoint(self, checkpoint, baseline, now):
        if (self.index or self.pending is not None or self.active_id is not None or not self.running
                or checkpoint != CheckpointHold.from_plan(self.plan,checkpoint.phase,checkpoint.stretched)):
            raise ValueError('续做只适用于新的、已核对的单步会话')
        checkpoint.validate_baseline(baseline)
        self._last_time=self._time(now)
        if baseline:
            self._adopt_checkpoint(checkpoint,now)
            return
        self.index=checkpoint.phase
        self.pending=checkpoint
        self._pending_requested_at=now
        return checkpoint

    def _adopt_checkpoint(self, checkpoint, at):
        self.pending=self._pending_requested_at=None
        self.active_id=checkpoint.active
        self.index=checkpoint.phase if checkpoint.stretched else checkpoint.phase+1
        self.manual_trim=checkpoint.stretched
        self.transfer_ack_at=at if checkpoint.stretched else None
        self.deadline=at+(OVERLAP_HOLD_S if checkpoint.stretched else self._phase_dwell(checkpoint.phase))

    def request_restore(self,phase,before,now):
        if (not self.running or not self.suspended or self.pending is not None
                or self.transfer_ack_at is not None
                or not 0<=phase<self.plan.length):
            raise ValueError('当前不能恢复认定拍')
        active=self.plan.active_at(phase)
        for p,f in FIRST.items():
            if getattr(self.plan,'run_outlets',None) is not None and THROATS[p] not in self.plan.run_outlets:
                continue
            if f in before-active and SECOND[p] not in before & active:
                raise ValueError(f'请先完成 {p} 的三极直拉收尾，再恢复拍号')
        self._pending_requested_at=self._last_time=self._time(now)
        self._pending_resume_anchor=None
        self.pending=ResumeHold(phase,active)
        return self.pending

    def resume_known(self,phase,active,now):
        if (not self.running or not self.suspended or self.pending is not None
                or self.transfer_ack_at is not None or not 0<=phase<self.plan.length or active!=self.plan.active_at(phase)):
            raise ValueError('不能复用非本拍的电极状态')
        self.index=phase+1;self.active_id=active
        self.suspended=False;self.deadline=self._time(now)+self._phase_dwell(phase)

    def _phase_dwell(self,phase):
        return max(self.dwell_s,OVERLAP_HOLD_S if any(f<=phase<s for _,_,f,s in self.plan.pulls.values()) else 0)

    def next_request(self,now,manual_step=False):
        if self.suspended:return None
        restoring=self.transfer_ack_at is not None
        if restoring and self.manual_trim and not manual_step:return None
        if restoring and now < self.transfer_ack_at+OVERLAP_HOLD_S:return None
        target=super().next_request(now,manual_step=manual_step or restoring)
        if target is not None:
            pools=self.plan.finishing_at(self.index)
            if pools:
                hold=self.plan.electrical_stages(self.index)[0][2] if not restoring else target
                self.pending=DispenseCommand(self.index,hold,restoring)
                return self.pending
        return target

    def applied(self,target,at):
        if isinstance(target,CheckpointHold):
            self._adopt_checkpoint(target,self._check_applied(target,at))
            return
        if isinstance(target,ResumeHold):
            at=self._check_applied(target,at)
            self.active_id=target.active
            self.pending=self._pending_requested_at=self._pending_resume_anchor=None
            self.index=target.phase+1
            self.suspended=False
            self.deadline=at+self._phase_dwell(target.phase)
            return
        if not isinstance(target,DispenseCommand):
            super().applied(target,at)
            self.deadline=max(self.deadline,at+self._phase_dwell(self.index-1))
            return
        if not target.restoring:
            at=self._check_applied(target,at)
            self.active_id=target.active
            self.transfer_ack_at=at
            self.deadline=at+OVERLAP_HOLD_S
            self.pending=self._pending_requested_at=self._pending_resume_anchor=None
            return
        super().applied(target,at)
        self.active_id=target.active
        self.deadline=max(at,self.transfer_ack_at+self._phase_dwell(target.phase))
        if getattr(self,'clock_enabled',False):self.deadline=max(self.deadline,at+self.dwell_s)
        if self.manual_trim:
            # A second click on the relabelled button must not start the next phase.
            self.deadline=max(self.deadline,at+max(self.dwell_s,OVERLAP_HOLD_S))
        self.transfer_ack_at=None
        self.manual_trim=False


class GlobalPlan(OpenLoopPlan):
    allow_core_starts = False

    def __post_init__(self):
        super().__post_init__()
        spans={}
        for d,route in self.routes.items():
            path=[p for p in route if p is not None]
            if not path:raise ValueError('无有效出液路线')
            src=path[0]
            if self.allow_core_starts and src<=400:
                if route[0] is None or None in route:raise ValueError('场内液滴不得延迟出现或消失')
                continue
            if src not in THROATS:
                src=next((p for p,t in THROATS.items() if t==src),None)
                if src is None:raise ValueError('未知出液起点')
            t,f,s=THROATS[src],FIRST[src],SECOND[src]
            prefix=[p for p,_ in groupby(path)]
            if prefix[:1]==[src]:prefix=prefix[1:]
            if prefix[:3]!=[t,f,s]:raise ValueError(f'{d} 必须从 {src} 经 {t}、{f} 直拉至 {s}')
            spans[d]=(src,route.index(t),route.index(f),route.index(s))
        object.__setattr__(self,'pulls',spans)

    def positions_at(self,index):
        return {d:i for d,i in super().positions_at(index).items() if i is not None}

    def moved_at(self,index):
        prev=self.positions_at(index-1) if index else {}
        return {d:i for d,i in self.positions_at(index).items() if index and prev.get(d)!=i}

    def active_at(self,index):
        positions=self.positions_at(index)
        occupied=frozenset(positions.values())
        return occupied | HOLD_ONLY

    def finishing_at(self,index):
        return frozenset(p for p,_,_,s in self.pulls.values() if index==s)

    def electrical_stages(self,index):
        active=self.active_at(index);pools=self.finishing_at(index)
        if pools:
            hold=active|{FIRST[p] for p in pools}
            return (('出口、第一格、第二格同时保持',0,hold),('保持出口和第二格，只关第一格',OVERLAP_HOLD_S,active))
        return (('整拍',0,active),)

    def limit_reason(self,index,limits):
        moving=len(self.moved_at(index));on=max(len(ids) for _,_,ids in self.electrical_stages(index))
        if moving>limits[0] or on>limits[1]:
            return f'第 {index} 拍需移动 {moving} 滴、同时导通 {on} 极；超过本次设定上限，未发命令'
        return ''

    def export_frames(self,path):
        previous=self.hold_ids
        def ids(values):return ' '.join(map(str,sorted(values)))
        with Path(path).open('x',encoding='utf-8-sig',newline='') as f:
            w=csv.writer(f)
            w.writerow(['全局拍','事务阶段','三极同开回执后最短延迟/s','开启','关闭','保持导通','事务后全部导通','本拍移动目标','实际到位'])
            for k in range(self.length):
                for stage,delay,current in self.electrical_stages(k):
                    w.writerow([k,stage,delay,ids(current-previous),ids(previous-current),ids(current&previous),
                                ids(current),ids(self.moved_at(k).values()),'未验证'])
                    previous=current


def load_plan(active=()):
    if 406 in active:
        raise ValueError('406 无样品，本次不保持；请先手动关闭 406 再预检')
    if set(active)-(POOLS | set(THROATS.values())):
        raise ValueError('起始状态包含本次供液池与出口以外的活动电极；不自动清除或接管')
    routes=json.loads(BENCH_ROUTES.read_text(encoding='utf8'))
    reference=json.loads((PRESETS/'ZJU写字母.json').read_text(encoding='utf8'))
    goals={electrode_id(*c) for c in bench_target_cells(reference['settings']['target_shape_cells'])}
    plan=GlobalPlan(routes,frozenset(active),frozenset())
    edges={(electrode_id(*s),electrode_id(*t)) for s,t in RESERVOIR_CONNECTIONS.items()}
    counts=Counter()
    for d,route in plan.routes.items():
        start=next((n for n,i in enumerate(route) if i is not None),len(route))
        path=route[start:]
        if (not path or path[0] not in THROATS.values() or any(type(i) is not int or
                not 1<=i<=420 or i in reminder_ids() for i in path)):
            raise ValueError('无效出滴、故障区或中途液滴消失')
        counts[plan.pulls[d][0]]+=1
        for a,b in zip(path,path[1:]):
            if a!=b and (a,b) not in edges and not (max(a,b)<=400 and
                    sum(abs(x-y) for x,y in zip(cell(a),cell(b)))==1):
                raise ValueError('路径存在非相邻移动')
    if (counts!=Counter(dict.fromkeys(POOLS,5)) or len(goals)!=len(routes)
            or {path[-1] for path in plan.routes.values()}!=goals):
        raise ValueError('六池分配或 ZJU 终态不符')
    if set(plan.positions_at(0).values())!=set(THROATS.values()):
        raise ValueError('首拍须从六个已加样出口开始')
    validate_bench_stages(plan,HOLD_ONLY)
    return plan


def validate_bench_stages(plan,held):
    for src,k,j,n in plan.pulls.values():
        if FIRST[src] in plan.active_at(n):
            raise ValueError(f'{src} 收尾时第一格仍被其他任务占用')
    prev={}
    for k in range(plan.length):
        now=plan.positions_at(k)
        extended={}
        for d,(p,t,f,s) in plan.pulls.items():
            if f<=k<=s:
                extended[d]={THROATS[p]} | ({FIRST[p]} if k==s else set())
        for d,pads in extended.items():
            for e,pos in now.items():
                if e!=d and any(in_pull_risk_zone(cell(x),cell(y)) for x in pads
                              for y in {pos,prev.get(e,pos)}|extended.get(e,set())):
                    raise ValueError(f'第 {k} 拍 {d} 的出液保持区与 {e} 冲突')
        for _,_,ids in plan.electrical_stages(k):
            blocked=ids & (reminder_ids()|POOLS|{406})
            if blocked or not held<=ids or plan.limit_reason(k,BENCH_LIMITS):
                raise ValueError(f'第 {k} 拍出液子阶段超过导通上限或命中禁用电极 {sorted(blocked)}')
        for d,pos in now.items():
            pull=plan.pulls.get(d)
            for h in held:
                if in_pull_risk_zone(cell(pos),cell(h)) and not (
                        pull and h==THROATS[pull[0]] and pull[1]<=k<pull[3] and pos in (h,FIRST[pull[0]])):
                    raise ValueError(f'第 {k} 拍 {d} 进入常开出口 {h} 的拉拽区')
        for a,b in combinations(now,2):
            if in_pull_risk_zone(cell(now[a]),cell(now[b])):
                raise ValueError(f'第 {k} 拍存在同格/间距冲突')
            for i,j in ((a,b),(b,a)):
                if i in prev and j in prev and prev[i]!=now[i] and in_pull_risk_zone(cell(now[i]),cell(prev[j])):
                    raise ValueError(f'第 {k} 拍存在交换/拉拽冲突')
        prev=now
