"""Target patterns contain geometry only. Real starting positions are supplied afresh."""
from dataclasses import dataclass, replace
import json
from pathlib import Path
from random import Random

from dmf import build_multi_droplet_assignments
from dmf.layout import CORE_CELLS, RESERVOIR_CONNECTIONS, electrode_id, cell_from_electrode_id as cell
from .cse_simulation import CsePlan, OutletPlanner, OFFSETS, _check_paths, build_letter
from .timed_mixing import reminder_ids
from .zju_global import THROATS, FIRST, SECOND, validate_bench_stages

CUSTOM = '自由布局'
KIND = CUSTOM + ' 实物规划'
PRESETS = Path(__file__).resolve().parents[1]/'presets'


def valid_ids(values):
    if any(type(i) is not int or not 1<=i<=400 for i in values):raise ValueError('核心电极编号应为 1–400')
    return set(values)


def decode_pattern(data):
    settings=data.get('settings') if isinstance(data,dict) else None
    if not isinstance(settings,dict) or 'target_shape_cells' not in settings:
        raise ValueError('需要目标图案 JSON，不接受旧路线或电极指令')
    def ids(key):
        points=settings.get(key,[])
        if not isinstance(points,list):raise ValueError('图案坐标不是数组')
        out=set()
        for rc in points:
            if not isinstance(rc,list) or len(rc)!=2 or any(type(v) is not int or not 0<=v<20 for v in rc):
                raise ValueError('图案坐标须为核心阵列内的零基行、列')
            out.add(electrode_id(*rc))
        return out
    goals,obstacles=ids('target_shape_cells'),ids('obstacle_cells')
    if not goals or goals & obstacles:raise ValueError('目标为空或与障碍重叠')
    return goals,obstacles


def encode_pattern(goals,blocks):
    settings={k:[list(cell(i)) for i in sorted(valid_ids(v))] for k,v in
              [('target_shape_cells',goals),('obstacle_cells',blocks)]}
    data={'schema':'bench_target_pattern_v1','settings':settings}
    decode_pattern(data)
    return data


def letter_pattern(name):
    goals,blocks=decode_pattern(json.loads((PRESETS/f'{name}写字母.json').read_text(encoding='utf-8-sig')))
    dr,dc=OFFSETS[name]
    return {electrode_id(r+dr,c+dc) for r,c in map(cell,goals)},blocks


@dataclass(frozen=True)
class LayoutPlan(CsePlan):
    allow_core_starts=True

    def bind_initial(self,active):
        pools={p for p,t in THROATS.items() if t in self.run_outlets}
        if set(active)-(pools|self.active_at(0)):
            raise ValueError('当前另有未纳入方案的电极导通，请先人工核对')
        return replace(self,hold_ids=frozenset(active))


def build_layout(core,pools,goals,blocks,unknown):
    core,goals,blocks,unknown=map(valid_ids,(core,goals,blocks,unknown))
    if not goals:raise ValueError('请先设置目标')
    blocked=set(map(cell,blocks|reminder_ids()))
    for r,c in map(cell,unknown):
        blocked.update((r+i,c+j) for i in (-1,0,1) for j in (-1,0,1))
    if any(cell(i) in blocked for i in core|goals):raise ValueError('起点或目标在障碍、故障或不确定位置的保护区内')
    sources={p for p in pools if p in THROATS and all(cell(i) not in blocked for i in
             (p,THROATS[p],FIRST[p],SECOND[p]))}
    if len(core)<len(goals) and not sources:raise ValueError('已确认的场内液滴数量不足，无可用供液池')
    held=frozenset(THROATS[p] for p in sources)
    edge={c:RESERVOIR_CONNECTIONS[c] for c in map(cell,sources|set(held))}
    planner=OutletPlanner(sources,edge)
    if set(map(cell,goals)) & planner.guards:raise ValueError('目标位于常开出口保护区')
    def checked(routes):
        plan=LayoutPlan(routes,held,frozenset(),run_outlets=held)
        if not goals<=set(plan.positions_at(plan.length-1).values()):raise ValueError('目标未全部覆盖')
        _check_paths(plan.routes,blocked,edge)
        validate_bench_stages(plan,held)
        return plan
    # Retain validated dense-letter schedules when they fit the actual obstacles.
    for name in OFFSETS:
        preset,_=letter_pattern(name)
        if goals==preset and sources and not core & goals:
            try:
                routes=dict(build_letter(sources,name).routes)
                routes.update({f'H{i}':[i] for i in sorted(core)})
                return checked(routes)
            except (ValueError,RuntimeError):pass
    if len(goals)>50:raise ValueError('本次任务最多 50 个目标')
    sources_for_assignment=sources if len(goals)>len(core) else set()
    capacity=max(1,(len(goals)-len(core)+max(1,len(sources))-1)//max(1,len(sources)))
    limits={cell(p):capacity for p in sources_for_assignment}
    limits.update({cell(i):1 for i in core})
    last='可用起点或安全路线不足'
    for seed in (None,8,1,2):
        order=sorted(map(cell,goals))
        if seed is not None:Random(seed).shuffle(order)
        try:
            assignments=build_multi_droplet_assignments(limits,order,planner,obstacles=blocked,source_capacity=limits)
            if len(assignments)!=len(goals):continue
            routes={};unused=set(core)
            for a in assignments:
                source=electrode_id(*a.source)
                if source in core:
                    unused.remove(source)
                    route=[source if p is None else electrode_id(*p) for p in a.scheduled_path]
                    if route[0]!=source:raise ValueError('场内起点不一致')
                else:
                    route=[None if p is None or p==a.source else electrode_id(*p) for p in a.scheduled_path]
                routes[f'D{a.droplet_id}']=route
            routes.update({f'H{i}':[i] for i in unused})
            return checked(routes)
        except (ValueError,RuntimeError) as exc:last=str(exc)
    raise ValueError('未找到通过逐拍校验的方案：'+last)


if __name__=='__main__':
    import sys
    try:
        p=build_layout(**json.load(sys.stdin))
        print(json.dumps([dict(p.routes),sorted(p.run_outlets)]))
    except (ValueError,RuntimeError) as exc:sys.exit(str(exc))
