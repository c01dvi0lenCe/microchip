import unittest

from controllers.open_loop_sequence import compile_picked_routes
from dmf.layout import CORE_CELLS, cell_from_electrode_id as cell
from dmf.planning.geometry import pull_risk_neighbors
from controllers.timed_mixing import reminder_ids


class PickedRoutes(unittest.TestCase):
    def plan(self,pairs,blocked=()):
        return compile_picked_routes([(cell(s),cell(t)) for s,t in pairs],set(map(cell,blocked)))

    def test_crossing_inserts_waits_preserving_original_sources(self):
        plan=self.plan([(204,212),(148,268)])
        self.assertEqual(plan.positions_at(0),{'D1':204,'D2':148})
        self.assertEqual(plan.positions_at(plan.length-1),{'D1':212,'D2':268})
        self.assertTrue(any(a==b for p in plan.routes.values() for a,b in zip(p,p[1:])))
        for k in range(1,plan.length):
            p,q=plan.positions_at(k-1),plan.positions_at(k)
            self.assertTrue(all(cell(j) not in pull_risk_neighbors(cell(i)) for i in (p['D1'],q['D1'])
                                for j in (p['D2'],q['D2'])))

    def test_detours_around_stationary_droplet(self):
        plan=self.plan([(204,212),(208,208)],blocked=(207,))
        self.assertEqual(plan.routes['D2'],(208,))
        self.assertNotIn(207,plan.routes['D1'])
        self.assertFalse(set(map(cell,plan.routes['D1'])) & pull_risk_neighbors(cell(208)))

    def test_rejects_conflicting_starts_goals_and_protected_cell(self):
        for pairs in ([(204,212),(205,268)],[(204,212),(148,211)],[(204,91)]):
            with self.subTest(pairs=pairs),self.assertRaises(ValueError):self.plan(pairs)

    def assert_safe_pick(self, plan, pairs, obstacles=()):
        starts, goals = zip(*pairs)
        self.assertEqual(list(plan.positions_at(0).values()), list(starts))
        self.assertEqual(list(plan.positions_at(plan.length-1).values()), list(goals))
        for t in range(1, plan.length):
            moves = list(zip(plan.positions_at(t-1).values(), plan.positions_at(t).values()))
            for i, (old, new) in enumerate(moves):
                self.assertNotIn(new, set(obstacles) | reminder_ids())
                self.assertLessEqual(sum(abs(a-b) for a,b in zip(cell(old),cell(new))), 1)
                for x, y in moves[i+1:]:
                    self.assertTrue(all(cell(b) not in pull_risk_neighbors(cell(a))
                                        for a in (old, new) for b in (x, y)))

    def test_seven_clicked_pairs_find_parallel_detour(self):
        pairs = [(126,128),(189,211),(224,310),(271,243),(215,142),(207,217),(286,172)]
        plan = self.plan(pairs)
        self.assert_safe_pick(plan, pairs)
        self.assertTrue(any(sum(plan.positions_at(t)[g] != plan.positions_at(t-1)[g]
                                for g in plan.routes) > 1 for t in range(1,plan.length)))

    def test_swap_goals_at_different_locations_without_touching_held_electrode(self):
        for a in (142, 224):
            with self.subTest(a=a):
                pairs = [(a,a+6),(a+6,a)]
                held, obstacle = a+22, a-17
                plan = compile_picked_routes([(cell(s),cell(t)) for s,t in pairs],
                                             {cell(obstacle)}, active={held})
                self.assert_safe_pick(plan, pairs, [obstacle])
                self.assertEqual(plan.hold_ids, {held})
                for route in plan.routes.values():
                    self.assertFalse(set(map(cell,route)) & pull_risk_neighbors(cell(held)))

    def test_head_on_swap_in_single_cell_wide_corridor_still_rejected(self):
        corridor = {cell(i) for i in range(222,230)}
        with self.assertRaises(ValueError):
            compile_picked_routes([(cell(222),cell(229)),(cell(229),cell(222))],
                                  CORE_CELLS - corridor)

    def test_detour_keeps_task_goal_in_startup_transaction_not_external_holds(self):
        pairs = [(126,128),(189,211),(224,310),(271,243),(215,142),(207,217),(286,172)]
        plan = compile_picked_routes([(cell(s),cell(t)) for s,t in pairs], (), active={128,350})
        self.assertEqual(plan.startup_clear_ids, {128})
        self.assertEqual(plan.hold_ids, {350})
        self.assert_safe_pick(plan, pairs)
