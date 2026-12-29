"""Produce a read-only ZJU schedule and source-frame review; no device I/O."""
import argparse
import csv
import hashlib
import json
from collections import Counter
from itertools import combinations
from pathlib import Path
from random import Random

from controllers.timed_mixing import reminder_ids
from dmf import AStarPlanner, build_multi_droplet_assignments
from dmf.layout import (CORE_CELLS, RESERVOIR_CONNECTIONS, SIDE_RESERVOIR_LARGE,
                        cell_from_electrode_id as cell, electrode_id, in_pull_risk_zone)


class StraightOutletPlanner(AStarPlanner):
    """The bench dispenser has a fixed axial prefix before normal A* routing."""
    def __init__(self,*args):
        super().__init__(*args)
        from controllers.zju_global import HOLD_ONLY
        self.guards={pos for pos in CORE_CELLS if any(in_pull_risk_zone(pos,cell(t)) for t in HOLD_ONLY)}

    def plan(self,start,goal,obstacles=()):
        from controllers.zju_global import THROATS,FIRST,SECOND
        src=electrode_id(*start)
        if src not in THROATS:
            return super().plan(start,goal,set(obstacles)|self.guards)
        prefix=[start,cell(THROATS[src]),cell(FIRST[src])]
        second=cell(SECOND[src])
        blocked=set(obstacles)
        if blocked.intersection(prefix+[second]) or goal in prefix or goal in self.guards:return []
        tail=super().plan(second,goal,blocked.union(prefix,self.guards))
        return prefix+tail if tail else []


def build(preset, pools, *, bench=False):
    sources = {cell(i) for i in pools}
    if not sources or not sources <= SIDE_RESERVOIR_LARGE:
        raise ValueError("Invalid source pad")
    settings = json.loads(preset.read_text(encoding="utf8"))["settings"]
    goals = list(map(tuple, settings["target_shape_cells"]))
    if bench:
        from controllers.zju_global import bench_target_cells
        goals = bench_target_cells(goals)
        # Target ordering affects greedy assignment and which parked drops block an outlet.
        # Freeze this verified order for the shifted bench pattern only.
        Random(8).shuffle(goals)
    throats = {RESERVOIR_CONNECTIONS[s] for s in sources}
    edges = {s: RESERVOIR_CONNECTIONS[s] for s in sources | throats}
    blocked = set(map(cell, reminder_ids())) | set(map(tuple, settings["obstacle_cells"]))
    if (sources | throats) & blocked:
        raise ValueError("Fault at selected source or outlet: " +
                         str(sorted(electrode_id(*s) for s in (sources | throats) & blocked)))
    assignments = build_multi_droplet_assignments(sources, goals,
        (StraightOutletPlanner if bench else AStarPlanner)(20, 20, CORE_CELLS.union(edges), edges), obstacles=blocked,
        source_capacity=dict.fromkeys(sources, 5))
    if len(assignments) != len(goals) or {a.target for a in assignments} != set(goals):
        raise ValueError("Incomplete ZJU schedule")
    counts = Counter(electrode_id(*a.source) for a in assignments)
    if max(counts.values()) > 5:
        raise ValueError("Nominal source capacity exceeded")
    timeline = []
    prev = {}
    for k in range(int(bench),max(len(a.scheduled_path) for a in assignments)):
        now, moves, release, wait, park = {}, [], {}, {}, {}
        for a in assignments:
            path = a.scheduled_path
            pos = path[min(k, len(path)-1)]
            d = a.droplet_id
            if pos is None or (bench and pos==a.source):
                if d in prev:
                    raise ValueError("Track disappeared")
                continue
            if pos in blocked:
                raise ValueError("Fault or obstacle in schedule")
            eid = electrode_id(*pos)
            now[d] = pos
            if d not in prev:
                if pos != (edges[a.source] if bench else a.source):
                    raise ValueError("Invalid release")
                release[d] = eid
            elif prev[d] != pos:
                old = prev[d]
                if not (edges.get(old) == pos or
                        (old in CORE_CELLS and pos in CORE_CELLS and
                         sum(abs(x-y) for x,y in zip(old,pos)) == 1)):
                    raise ValueError("Nonadjacent move")
                moves.append((d,electrode_id(*old),eid))
            elif pos == a.target and k >= len(path)-1:
                park[d] = eid
            else:
                wait[d] = eid
        for d,e in combinations(now,2):
            if in_pull_risk_zone(now[d],now[e]):
                raise ValueError(f"Occupancy conflict at {k}: {d},{e}")
            for i,j in ((d,e),(e,d)):
                if i in prev and j in prev and prev[i] != now[i] and in_pull_risk_zone(now[i],prev[j]):
                    raise ValueError(f"Transition conflict at {k}: {i},{j}")
        timeline.append(dict(step=len(timeline), moves=moves, release=release, wait=wait, parked=park,
                             expected={d:electrode_id(*p) for d,p in now.items()}))
        prev = now
    return counts, timeline


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("out",type=Path)
    ap.add_argument("photo",type=Path)
    ap.add_argument("--pools",type=int,nargs="+",required=True)
    ap.add_argument("--bench",action="store_true",help="Verify all assignments against the GUI preset and export its electrical frames")
    args=ap.parse_args()
    root=Path(__file__).resolve().parents[1]
    preset=root/"presets/ZJU写字母.json"
    counts,steps=build(preset,args.pools,bench=args.bench)
    bench=None
    if args.bench:
        from controllers.zju_global import HOLD_ONLY, POOLS, load_plan
        bench=load_plan()
        if set(args.pools)!=POOLS or bench.length!=len(steps):
            raise ValueError("Generated schedule does not match the bench preset")
        for s in steps:
            k=s["step"]
            if bench.positions_at(k)!={f'D{d}':i for d,i in s["expected"].items()}:
                raise ValueError(f"Different GUI schedule at step {k}")
            s["commanded_on_ids"]=sorted(bench.active_at(k))
            s["electrical_stages"]=[dict(stage=stage,minimum_delay_after_overlap_ack_s=delay,
                    commanded_on_ids=sorted(current)) for stage,delay,current in bench.electrical_stages(k)]
    args.out.mkdir(parents=True,exist_ok=False)
    if bench:bench.export_frames(args.out/"逐拍电极开关.csv")
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    (args.out/"schedule.json").write_text(json.dumps(dict(source_photo=str(args.photo),
        photo_sha256=sha(args.photo),preset_sha256=sha(preset),reservoir_allocations=counts,
        forbidden=sorted(reminder_ids()),always_on_outlets=sorted(HOLD_ONLY) if bench else [],
        electrical_frames_verified=bool(bench),physical_steps_observed=0,hardware_output=False,
        steps=steps),ensure_ascii=False,indent=2),encoding="utf8")
    def entries(items):
        return "; ".join(f"D{d}: {i}" for d,i in items.items())
    with (args.out/"全局步表.csv").open("x",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(["全局拍","并行移动数","本拍移动","出口新任务（非实测）" if bench else "池内新任务（非已出滴）","等待","已停靠保持",
                    "本拍移动到的格（待图像核查）","全局预期位置（非实测）"])
        for s in steps:
            w.writerow([s["step"],len(s["moves"]),"; ".join(f"D{d}: {a}→{b}" for d,a,b in s["moves"]),
                        entries(s["release"]),entries(s["wait"]),entries(s["parked"]),
                        "; ".join(str(b) for _,_,b in s["moves"]),entries(s["expected"])])
    print(f"{len(steps)-1} transitions; peak moving {max(len(s['moves']) for s in steps)}; "
          f"allocation {dict(sorted(counts.items()))}")
    for s in steps[:3]:print(s)


if __name__=="__main__":
    main()
