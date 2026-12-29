import unittest

from controllers.visual_execution import phase_permission
from controllers.bench_layout_plan import LayoutPlan


class PermissionTests(unittest.TestCase):
    def setUp(self):
        self.plan = LayoutPlan({'D1':(43,44,45), 'D2':(203,204,205)},frozenset(),frozenset(),run_outlets=frozenset())
        self.rows = {'D1':dict(b=44,c=45,step_ready=True,evidence_ns=900),
                     'D2':dict(b=204,c=205,step_ready=True,evidence_ns=800)}

    def gate(self, extra=()):
        return phase_permission(self.plan,1,self.rows,{44,204},set(),set(extra),930)

    def test_slowest_fresh_evidence_is_the_group_deadline(self):
        proof, reason=self.gate()
        self.assertEqual(reason,'')
        self.assertEqual(proof,250_000_800)
        self.rows['D2']['step_ready']=False
        self.assertIsNone(self.gate()[0])

    def test_wrong_successor_or_foreign_occupancy_prevents_advance(self):
        self.assertIsNone(self.gate([46])[0])
        self.rows['D1']['c']=64
        self.assertIsNone(self.gate()[0])

    def test_wet_outlet_is_only_supply_not_arrival(self):
        plan=LayoutPlan({'D1':(411,387,367)},frozenset(),frozenset(),run_outlets=frozenset({411}))
        self.assertIsNone(phase_permission(plan,0,{},set(),set(),set(),930)[0])
        self.assertIsNotNone(phase_permission(plan,0,{},set(),{412},set(),930)[0])
        self.assertIsNone(phase_permission(plan,1,{},set(),{412},set(),930)[0])

    def test_empty_core_can_start_only_the_planned_verified_supply(self):
        plan=LayoutPlan({'D1':(None,411,387,367)},frozenset(),frozenset(),run_outlets=frozenset({411}))
        self.assertIsNone(phase_permission(plan,0,{},set(),set(),set(),930)[0])
        self.assertIsNone(phase_permission(plan,0,{},set(),{412},{122},930)[0])
        self.assertIsNotNone(phase_permission(plan,0,{},set(),{412},set(),930)[0])
