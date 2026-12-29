"""Bounded space-time detours for already placed, individually assigned core droplets."""
from heapq import heappop, heappush

from ..layout import CORE_CELLS
from .geometry import pull_risk_neighbors


def _reserve(reserved, path):
    # After the final transition, the goal remains occupied indefinitely.
    while len(reserved) <= len(path):
        reserved.append(reserved[-1].copy())
    for t, zone in enumerate(reserved):
        zone.update(pull_risk_neighbors(path[min(t, len(path)-1)]))
        if t:
            zone.update(pull_risk_neighbors(path[min(t-1, len(path)-1)]))


def _find_path(start, goal, blocked, reserved, other_starts, budget):
    if start in blocked or goal in blocked or goal in reserved[-1]:
        return None, 0
    last = len(reserved)-1
    last_goal_conflict = max((t for t, zone in enumerate(reserved) if goal in zone), default=-1)
    root = (start, 0)
    costs, parent = {root: 0}, {root: None}
    queue = [(0, 0, 0, root)]
    expanded = 0
    while queue and expanded < budget:
        _, _, cost, key = heappop(queue)
        if costs[key] != cost:
            continue
        expanded += 1
        pos, t = key
        if pos == goal and t > last_goal_conflict:
            path = []
            while key is not None:
                path.append(key[0])
                key = parent[key]
            return path[::-1], expanded
        # Once reservations are static, revisiting a cell later cannot help.
        nt = min(t+1, last)
        zone = reserved[nt]
        if pos in zone:
            continue
        r, c = pos
        for nxt in ((r-1,c), (r+1,c), (r,c-1), (r,c+1), pos):
            if nxt not in CORE_CELLS or nxt in blocked or nxt in zone:
                continue
            if cost == 0 and nxt in other_starts:
                continue
            if nxt == goal and nt <= last_goal_conflict:
                continue
            nk = (nxt, nt)
            distance = cost+1
            if distance >= costs.get(nk, float('inf')):
                continue
            h = abs(nxt[0]-goal[0]) + abs(nxt[1]-goal[1])
            costs[nk], parent[nk] = distance, key
            heappush(queue, (distance+h, h, distance, nk))
    return None, expanded


def schedule_picked_detours(pairs, blocked, nominal_paths):
    moving = tuple(g for g,(s,t) in pairs.items() if s != t)
    long_first = tuple(sorted(moving, key=lambda g: -len(nominal_paths[g])))
    for order in dict.fromkeys((moving, moving[::-1], long_first, long_first[::-1])):
        budget = 8000  # per priority order, shared by all droplets
        paths = {g:[s] for g,(s,t) in pairs.items() if s == t}
        reserved = [set(),set()]
        for path in paths.values():
            _reserve(reserved, path)
        for g in order:
            start, goal = pairs[g]
            others = {v for k,(s,_) in pairs.items() if k != g for v in pull_risk_neighbors(s)}
            path, expanded = _find_path(start, goal, blocked, reserved, others, budget)
            budget -= expanded
            if not path:
                break
            paths[g] = path
            _reserve(reserved, path)
        else:
            return paths
    return None
