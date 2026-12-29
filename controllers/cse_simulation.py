"""Bench letter geometry using the existing scheduler. The solver has no device I/O."""
from dataclasses import dataclass
import json
from pathlib import Path
from random import Random

from dmf import AStarPlanner,build_multi_droplet_assignments
from dmf.layout import CORE_CELLS,RESERVOIR_CONNECTIONS,cell_from_electrode_id as cell,electrode_id,in_pull_risk_zone
from .timed_mixing import reminder_ids
from .zju_global import FIRST,SECOND,THROATS,GlobalPlan,validate_bench_stages,load_plan,TARGET_OFFSET

BENCH_KINDS={p:p+' 实物字形' for p in ('CSE','ZJU')}
OFFSETS={'CSE':(-2,0),'ZJU':TARGET_OFFSET}


@dataclass(frozen=True)
class CsePlan(GlobalPlan):
    run_outlets: frozenset | None = None

    def active_at(self,index):
        held=self.hold_ids if self.run_outlets is None else self.run_outlets
        return held|frozenset(self.positions_at(index).values())

    def bind_initial(self,active):
        pools={p for p,t in THROATS.items() if t in self.hold_ids}
        if set(active)-(pools|self.hold_ids):
            raise ValueError('存在本次供液池和出口以外的导通电极，不自动接管')
        return CsePlan(self.routes,frozenset(active),frozenset(),run_outlets=self.hold_ids)


class OutletPlanner(AStarPlanner):
    def __init__(self,sources,edges):
        super().__init__(20,20,CORE_CELLS.union(edges),edges)
        self.sources=sources
        self.guards={p for p in CORE_CELLS if any(in_pull_risk_zone(p,cell(THROATS[s])) for s in sources)}
    def plan(self,start,goal,obstacles=()):
        s=electrode_id(*start)
        if s not in self.sources:return super().plan(start,goal,set(obstacles)|self.guards)
        prefix=[start,cell(THROATS[s]),cell(FIRST[s])]
        second=cell(SECOND[s])
        if set(obstacles).intersection(prefix+[second]) or goal in prefix or goal in self.guards:return []
        tail=super().plan(second,goal,set(obstacles).union(prefix,self.guards))
        return prefix+tail if tail else []


def build_cse(visible):
    return build_letter(visible,'CSE')


def _check_paths(routes,blocked,edge):
    for route in routes.values():
        first=next((i for i,p in enumerate(route) if p is not None),None)
        if first is None:raise ValueError('液滴没有出液路径')
        path=route[first:]
        if any(p is None or cell(p) in blocked for p in path):raise ValueError('路径不连续或经过故障区')
        for a,b in zip(path,path[1:]):
            x,y=cell(a),cell(b)
            if x!=y and edge.get(x)!=y and not (x in CORE_CELLS and y in CORE_CELLS and
                    sum(abs(k-j) for k,j in zip(x,y))==1):raise ValueError('存在跨格跳步')


def build_letter(visible,letter):
    if letter not in OFFSETS:raise ValueError('未知字形')
    blocked=set(map(cell,reminder_ids()))
    sources={s for s in visible if s in THROATS and
             not {cell(i) for i in (s,THROATS[s],FIRST[s],SECOND[s])}&blocked}
    if not sources:raise ValueError('没有视觉可见且出口可用的储液池')
    if letter=='ZJU' and sources==set(THROATS):
        recorded=load_plan()
        return CsePlan(recorded.routes,frozenset(THROATS.values()),frozenset())
    preset=Path(__file__).resolve().parents[1]/'presets'/f'{letter}写字母.json'
    data=json.loads(preset.read_text(encoding='utf8'))['settings']
    # Translate the whole bench pattern away from outlet approaches; never edit the preset.
    dr,dc=OFFSETS[letter]
    goals=[(r+dr,c+dc) for r,c in data['target_shape_cells']]
    blocked.update(map(tuple,data['obstacle_cells']))
    bottom_parked=letter=='CSE' and sources==set(THROATS)-{412}
    if bottom_parked:blocked.update(cell(i) for i in range(341,401))
    held=frozenset(THROATS[s] for s in sources)
    edge={c:RESERVOIR_CONNECTIONS[c] for c in map(cell,sources|set(held))}
    planner=OutletPlanner(sources,edge)
    if not set(goals)<=CORE_CELLS-(planner.guards|blocked):raise ValueError('目标超界或与故障、出口保护区重叠')
    # Assumed sample budget for simulation only; an image cannot measure yield.
    capacity=(len(goals)+len(sources)-1)//len(sources)
    if bottom_parked:
        from .bench_fill_order import packed_fill
        routes=packed_fill(goals,sources,planner,blocked,capacity)
        plan=CsePlan(routes,held,frozenset())
        if set(plan.positions_at(plan.length-1).values())!={electrode_id(*g) for g in goals}:
            raise ValueError('五池路线未形成完整字形')
        _check_paths(routes,blocked,edge)
        validate_bench_stages(plan,held)
        return plan
    last='未找到完整调度'
    for seed in (8,0,1,2,3,4,5,6):
        ordered=goals.copy();Random(seed).shuffle(ordered)
        try:
            assignments=build_multi_droplet_assignments(set(map(cell,sources)),ordered,planner,
                obstacles=blocked,source_capacity={cell(s):capacity for s in sources})
            if len(assignments)!=len(goals):continue
            if any(sum(a.source==cell(s) for a in assignments)>capacity for s in sources):continue
            routes={f'D{a.droplet_id}':[None if p is None or p==a.source else electrode_id(*p)
                    for p in a.scheduled_path[1:]] for a in assignments}
            plan=CsePlan(routes,held,frozenset())
            if set(plan.positions_at(plan.length-1).values())!={electrode_id(*g) for g in goals}:continue
            _check_paths(routes,blocked,edge)
            validate_bench_stages(plan,held)
            return plan
        except (ValueError,RuntimeError) as exc:last=str(exc)
    raise ValueError(f'未生成通过逐拍校验的 {letter} 方案：'+last)


def isolated_plan(visible, cancelled, letter='CSE'):
    """CPU-bound planning must not compete for the GUI interpreter lock."""
    import subprocess
    import sys
    with subprocess.Popen([sys.executable,'-X','utf8','-m','controllers.cse_simulation',
                           letter,*map(str,sorted(visible))],cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding='utf8',
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as worker:
        try:
            while not cancelled.is_set():
                try:out,err=worker.communicate(timeout=.15);break
                except subprocess.TimeoutExpired:continue
            else:raise ValueError('规划已取消')
            if worker.returncode:raise ValueError(err.strip() or '模拟规划进程退出')
            routes,held=json.loads(out)
            return CsePlan(routes,frozenset(held),frozenset())
        finally:
            if worker.poll() is None:worker.kill();worker.communicate()


if __name__=='__main__':
    import sys
    try:
        plan=build_letter(set(map(int,sys.argv[2:])),sys.argv[1])
        print(json.dumps([dict(plan.routes),sorted(plan.hold_ids)]))
    except (ValueError,RuntimeError) as exc:
        sys.exit(str(exc))
