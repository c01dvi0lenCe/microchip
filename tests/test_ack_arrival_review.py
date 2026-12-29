import unittest

from validation.review_ack_arrivals import group_proposal, rest_limit, window


class ArrivalReplayTests(unittest.TestCase):
    state = dict(eta_arr=.75, eta_release=.10, arrival_frames=5, arrival_duration_s=.25,
                 arrival_max_centroid_span_mm=.5, arrival_max_coverage_span=.15)
    template = dict(epoch=9, rear_limit=.52)

    def series(self, ident, src, dst):
        return [dict(mover=ident, source=src, target=dst, avi=i, sdk=i, ns=1000+i*125_000_000,
                     epoch=9, sequence=7, returned_ns=1100+i*125_000_000, valid=True, body=True,
                     source_px=2, source_fraction=.01, target_fraction=.97, xy_cell=(3.,4.),
                     rear_extent=.49, foreign_part=False)
                for i in range(5)]

    def test_temporal_and_tail(self):
        series=self.series('D1',42,43)
        def passed(data):
            return window(data,self.state,.18,True,'compact',self.template,end_only=True)
        self.assertIsNotNone(passed(series))
        self.assertIsNone(window(series,self.state,.18,True,'zero'))
        for update in [dict(sdk=9),dict(rear_extent=.7),dict(valid=False),dict(foreign_part=True),
                       dict(source_fraction=.2),dict(xy_cell=(3.,5.)),dict(epoch=11),dict(body=False)]:
            with self.subTest(update=update):
                self.assertIsNone(passed(series[:-1]+[dict(series[-1],**update)]))
        self.assertIsNone(passed(series[:-1]))
        self.assertIsNone(passed([dict(r,ns=i*40_000_000) for i,r in enumerate(series)]))
        self.assertIsNone(window(series,self.state,.18,True,'compact',None))

    def test_rest_requires_same_epoch_stable_source(self):
        pre=[dict(r,center_source=True,source_fraction=.96,target_fraction=.01)
             for r in self.series('D1',42,43)]
        self.assertAlmostEqual(rest_limit(pre,self.state,120)['rear_limit'],.49+2**.5/120)
        self.assertIsNone(rest_limit(pre[:-1]+[dict(pre[-1],epoch=3)],self.state,120))
        self.assertIsNone(rest_limit(pre[:-1]+[dict(pre[-1],center_source=False)],self.state,120))

    def test_parallel_barrier(self):
        for n in [1,3,6]:
            moves={f'D{i}':(42+40*i,43+40*i) for i in range(n)}
            history={k:self.series(k,*v) for k,v in moves.items()}
            templates={k:self.template for k in moves}
            flags=dict(seq=7,ack_ns=500,epoch=9,now_ns=500_001_200,registered=True,
                       reservations_safe=True,holds_verified=True)
            def decide(**override):
                return group_proposal(moves,history,templates,self.state,**(flags|override))
            self.assertTrue(decide())
            for override in [dict(reservations_safe=False),dict(holds_verified=False),
                             dict(registered=False),dict(now_ns=800_000_000),dict(seq=8)]:
                self.assertFalse(decide(**override))
            for changed in [dict(sdk=9),dict(rear_extent=.8),dict(target=295),
                            dict(returned_ns=900_000_000),dict(valid=False)]:
                last=history['D0'][-1]
                history['D0'][-1]=dict(last,**changed)
                self.assertFalse(decide())
                history['D0'][-1]=last
            history['D0'].append(dict(history['D0'][-1],valid=False))
            self.assertFalse(decide())  # An earlier stable window cannot advance a later step.
