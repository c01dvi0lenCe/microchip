"""Fill a dense physical letter without routing through already parked droplets."""
from functools import lru_cache

from dmf.layout import cell_from_electrode_id as cell,electrode_id


@lru_cache(maxsize=512)
def neighborhood(p):
    r,c=p
    return frozenset((r+dr,c+dc) for dr in (-1,0,1) for dc in (-1,0,1))


def packed_fill(goals,sources,planner,blocked,capacity):
    # Peel a reachable outer target from the finished pattern. In reverse order
    # every resulting path avoids the goals that will already be occupied.
    remaining=set(goals);budget=dict.fromkeys(sources,capacity);paths=[]
    while remaining:
        guards={g:neighborhood(g) for g in remaining}
        choices=[]
        for g in sorted(remaining):
            obstacles=blocked.union(*(ring for h,ring in guards.items() if h!=g))
            if g in obstacles:continue
            for s in sorted(budget):
                if not budget[s]:continue
                path=planner.plan(cell(s),g,obstacles)
                if path:choices.append((len(path),-budget[s],g,s,path))
        if not choices:raise ValueError(f'没有避开已停靠液滴的填字路线，剩余 {len(remaining)} 个目标')
        _,_,g,s,path=min(choices)
        budget[s]-=1;remaining.remove(g);paths.append(path[1:])

    # Reserve swept areas including both ends of a move, the outlet and first
    # electrode during dispensing, and the parked goal for all future phases.
    reservations=[];parked=set();routes={}
    for i,path in enumerate(reversed(paths),1):
        footprints=[]
        for t,p in enumerate(path):
            pads={p}
            if t:pads.add(path[t-1])
            if t<=2:pads.add(path[0])
            footprints.append(pads)
        for launch in range(len(reservations)+1):
            end=max(launch+len(path),len(reservations))
            if all(not (footprints[min(k-launch,len(path)-1)] if k<launch+len(path) else {path[-1]})
                   .intersection(reservations[k] if k<len(reservations) else parked)
                   for k in range(launch,end)):break
        else:raise ValueError('找不到安全释放时刻')
        routes[f'D{i}']=[None]*launch+[electrode_id(*p) for p in path]
        while len(reservations)<end:reservations.append(set(parked))
        for k in range(launch,end):
            pads=footprints[k-launch] if k-launch<len(path) else {path[-1]}
            for p in pads:reservations[k].update(neighborhood(p))
        parked.update(neighborhood(path[-1]))
    return routes
