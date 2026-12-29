"""Manual edits during one confirmed, paused ZJU phase."""

from .timed_mixing import reminder_ids
import time
from .zju_global import FIRST, SECOND, THROATS, OVERLAP_HOLD_S

LANES = {p:(p,t,FIRST[p],SECOND[p]) for p,t in THROATS.items()}


class Refill:
    def __init__(self, plan, phase):
        self.plan, self.phase = plan, phase
        self.baseline = self.active = plan.active_at(phase)
        held=getattr(plan,'run_outlets',None)
        self.lanes={p:lane for p,lane in LANES.items() if held is None or lane[1] in held}
        self.changed = False
        self.earliest = {p:time.monotonic()+OVERLAP_HOLD_S for p,t,f,s in self.lanes.values()
                         if p not in self.active and {t,f}<=self.active}

    def difference(self):
        return self.active ^ self.baseline

    def overlap_rejection(self,target,now):
        if getattr(self.plan,'run_outlets',None) is not None and any(
                i not in self.plan.run_outlets for i in target if i>400):
            return '本次未选用的出口和大池不能开启'
        for p,t,f,s in self.lanes.values():
            if p in target or t not in target:return f'本次大池 {p} 保持关，出口 {t} 持续开'
            if f in self.active:
                if f not in target and not (s in self.active and s in target and now>=self.earliest.get(p,0)):
                    return f'三极同开回执满 {OVERLAP_HOLD_S:g} 秒后才可关闭 {f}；{t} 和 {s} 保持开'
                if s in self.active and s not in target:return f'请先完成 {f} 的收尾'
                if s in target and s not in self.active and now<self.earliest.get(p,0):
                    return f'请先保持 {t}、{f} 双开满 {OVERLAP_HOLD_S:g} 秒，再开 {s}'
            elif f in target and (s in self.active or s in target):
                return f'第二格 {s} 尚未腾空，不能开始新的出液'
        return ''

    def reason(self, changes, max_on, now):
        if len(changes)!=1:return '每次只接受一个手动电极操作'
        for eid,state in changes.items():
            if type(eid) is not int or not 1<=eid<=420 or state not in (0,1):return '电极或开关值无效'
            if state and (eid in reminder_ids() or eid==406):
                return '故障保护区及本次无样品的 406 不点亮'
        target=(self.active-{i for i,v in changes.items() if not v}) | {i for i,v in changes.items() if v}
        if len(target)>max_on:return '超过本次导通上限'
        for p,t,f,s in self.lanes.values():
            if changes.get(s)==1 and s not in self.active and f not in self.active:
                return f'手动出液请先开第一格 {f}'
        return self.overlap_rejection(target,now)

    def applied(self, changes, at):
        before=self.active
        self.active=(before-{i for i,v in changes.items() if not v}) | {i for i,v in changes.items() if v}
        self.changed = True
        for p,t,f,s in self.lanes.values():
            if f not in self.active:
                self.earliest.pop(p,None)
            elif any(pads<=self.active and not pads<=before for pads in ({t,f},{t,f,s})):
                self.earliest[p]=at+OVERLAP_HOLD_S
