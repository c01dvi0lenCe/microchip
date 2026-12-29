import unittest
import cv2
import numpy as np

from dmf.vision.phase_body_contact import (
    CopperReference, EDGE,HIT,MISS,NA,PhaseReview,destinations,inspect_sites,origin,P)
from dmf.vision.live_array_sites import CLEAR,PRESENT,SPANNING,UNKNOWN


class Copper:
    revision=1

    def bounds(self,c):
        x,y=origin(c)
        outer=np.zeros((2*P,2*P),np.uint8)
        outer[11:37,11:37]=1
        inner=np.zeros_like(outer);inner[14:34,14:34]=1
        return x-12,y-12,outer,inner


class OpticalStep(unittest.TestCase):
    def sample(self,box,goals=None,reference=True,excluded=()):
        mask=np.zeros((26*P,26*P),np.uint8);x,y=origin(210)
        x1,y1,x2,y2=box;mask[y+y1:y+y2,x+x1:x+x2]=1
        cc=cv2.connectedComponentsWithStats(mask)
        return inspect_sites(cc,{210:SPANNING,211:PRESENT},{210:SPANNING,211:PRESENT},
                             goals or {'D':(210,211,'')},Copper() if reference else None,excluded)

    def stable(self,rows,n=5):
        w=PhaseReview()
        for i in range(1,n+1):w.add('step','live',i,i*125000000,i*125000000,0,rows)
        return w,w.states('step','live',n*125000000)['D']

    def test_handoff_does_not_require_settling_at_b(self):
        _,r=self.stable(self.sample((5,3,34,21)))
        self.assertFalse(r['arrived'])
        self.assertTrue(r['covered'] and r['contact_confirmed'] and r['step_ready'])

    def test_b_without_c_and_terminal(self):
        _,r=self.stable(self.sample((0,0,24,23)))
        self.assertTrue(r['arrived']);self.assertEqual(r['contact'],EDGE)
        self.assertFalse(r['step_ready'])
        _,r=self.stable(self.sample((-4,-4,29,29),{'D':(210,None,'终点')}))
        self.assertTrue(r['step_ready']);self.assertIsNone(r['contact_confirmed']);self.assertEqual(r['contact'],NA)

    def test_other_neighbor_is_not_c_no_reference_unknown(self):
        rows=self.sample((4,3,33,20),{'D':(210,230,'')})
        self.assertEqual(rows['D']['contact'],MISS)
        self.assertEqual(self.sample((4,3,33,20),reference=False)['D']['contact'],UNKNOWN)

    def test_shared_or_censored_mask_cannot_confirm(self):
        rows=self.sample((2,3,40,21),{'D':(210,211,''),'E':(211,212,'')})
        for r in rows.values():self.assertEqual((r['body'],r['contact']),(UNKNOWN,UNKNOWN))
        _,r=self.stable(self.sample((2,3,40,21),excluded=(211,)))
        self.assertFalse(r['step_ready'])

    def test_sdk_gap_stale_retraction_and_phase_reset(self):
        rows=self.sample((5,3,34,21))
        w,r=self.stable(rows);self.assertTrue(r['step_ready'])
        for i in range(3):w.add('step','live',5,625000000,625000000,0,rows)
        self.assertEqual(w.states('step','live',625000000)['D']['valid_count'],5)
        self.assertFalse(w.states('step','live',900000000))
        w.add('step','live',7,875000000,875000000,0,rows)
        self.assertFalse(w.states('step','live',875000000)['D']['step_ready'])
        w,r=self.stable(rows)
        w.add('step','live',6,750000000,750000000,0,self.sample((0,0,21,21)))
        self.assertFalse(w.states('step','live',750000000)['D']['contact_confirmed'])
        w.add('new','live',7,875000000,875000000,700000000,rows)
        self.assertFalse(w.states('new','live',875000000)['D']['step_ready'])
        self.assertFalse(w.states('step','live',875000000))

    def test_route_padding_wait_and_late_release(self):
        paths={'old':[210,210,211],'new':[None,112,113],'done':[1]}
        self.assertEqual(destinations(paths,0),{'old':(210,None,'本拍等待'),'done':(1,None,'终点')})
        self.assertEqual(destinations(paths,1)['old'],(210,211,''))
        self.assertTrue(all(i[1] is None for i in destinations(paths,2).values()))

    def test_fast_capture_needs_six_samples_for_time_span(self):
        row=self.sample((5,3,34,21));w=PhaseReview()
        for k in range(1,7):
            ns=k*52_000_000
            w.add('s','cam',k,ns,ns,0,row)
            state=w.states('s','cam',ns)['D']
            self.assertEqual(state['valid_count'],k)
            self.assertEqual(state['step_ready'],k==6)

    def test_each_drop_gets_its_own_clock_and_fast_drop_keeps_being_checked(self):
        w=PhaseReview()
        good=self.sample((5,3,34,21))['D']
        slow=dict(good,b=170,c=171)
        def tick(k,a,b):
            ns=k*100_000_000
            w.add('s','cam',k,ns,ns,0,{'fast':a,'slow':b})
            return w.states('s','cam',ns)
        for k in range(1,13):
            st=tick(k,dict(good,deferred=k%2==0),
                    dict(slow,contact=MISS if k<4 else HIT,deferred=k%2==1))
            if k==9:self.assertTrue(st['fast']['step_ready']);self.assertFalse(st['slow']['step_ready'])
        self.assertTrue(all(r['step_ready'] for r in st.values()))
        self.assertNotEqual(st['fast']['evidence_frame'],st['slow']['evidence_frame'])
        st=tick(13,dict(good,contact=MISS),slow)
        self.assertFalse(st['fast']['step_ready']);self.assertTrue(st['slow']['step_ready'])
        for k in range(14,19):st=tick(k,good,slow)
        self.assertTrue(st['fast']['step_ready'])
        for k in range(19,22):st=tick(k,dict(good,deferred=True),slow)
        self.assertFalse(st['fast']['step_ready']);self.assertTrue(st['slow']['step_ready'])
        self.assertFalse(tick(22,good,slow)['fast']['step_ready'])

    def test_high_resolution_copper_requires_clear_reference_and_budget(self):
        ref=CopperReference();rect=np.zeros((26*P,26*P,3),np.uint8)
        x,y=origin(211);rect[y+1:y+P-1,x+1:x+P-1,2]=100
        img=cv2.resize(rect,None,fx=2,fy=2,interpolation=cv2.INTER_NEAREST)
        h=np.diag([.5,.5,1.])
        cc=cv2.connectedComponentsWithStats(np.zeros(rect.shape[:2],np.uint8))
        ref.prepare('run',rect,h,cc,{211:CLEAR},source=img,deadline=0)
        self.assertEqual(ref.scale,2)
        self.assertIsNone(ref.bounds(211));self.assertNotIn(211,ref.cache)
        ref.prepare('run',rect,h,cc,{211:PRESENT},source=img)
        _,_,outer,inner=ref.bounds(211)
        self.assertTrue(inner.any() and (outer>=inner).all())
        self.assertIsNone(ref.bounds(210))
        ref.prepare('new mount',rect,h,cc,{211:PRESENT},source=img)
        self.assertIsNone(ref.bounds(211))

    def test_guard_uses_current_mask_and_does_not_refresh_old_witness(self):
        tasks={'D':(210,211,'')}
        def examine(right,prior,renew=()):
            mask=np.zeros((26*P,26*P),np.uint8);x,y=origin(210)
            mask[y+3:y+21,x+5:x+right]=1
            return inspect_sites(cv2.connectedComponentsWithStats(mask),{210:SPANNING,211:PRESENT},
                                 {210:SPANNING},tasks,Copper(),cohort=set(),previous=prior,renew=renew)
        initial=examine(34,{})
        self.assertFalse(examine(34,initial)['D'].get('deferred'))
        initial['D']['step_ready']=True
        guarded=examine(34,initial)
        self.assertTrue(guarded['D']['deferred'])
        self.assertFalse(examine(34,initial,{'D'})['D']['deferred'])
        self.assertNotEqual(examine(20,initial,{'D'})['D']['contact'],HIT)

    def test_expiry_during_silence_requires_new_window(self):
        rows=self.sample((5,3,34,21));w,_=self.stable(rows)
        self.assertFalse(w.states('step','live',875000001))
        w.add('step','live',6,870000000,900000000,0,rows)
        s=w.states('step','live',900000000)['D']
        self.assertFalse(s['step_ready']);self.assertEqual(s['valid_count'],1)
