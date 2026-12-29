import unittest
from dmf.vision.live_array_sites import PRESENT as P, CLEAR, UNKNOWN
from dmf.vision.phase_sites import PhaseSites
from controllers.open_loop_sequence import four_cell_choices

class PhaseTests(unittest.TestCase):
    def test_board_and_site_windows_allow_six_or_more_fast_frames(self):
        from dmf.vision.live_array_sites import Window
        board=Window();sites=PhaseSites()
        for k in range(1,7):
            ns=k*52_000_000
            board.add('s','cam',k,ns,ns,{22:P})
            sites.add('s','cam',{22},k,ns,ns,0,{22:P},{22:P})
            self.assertEqual(bool(board.stable()),k==6)
            self.assertEqual(bool(sites.ready_sites('s','cam',ns)),k==6)

    def test_local_tiles_count_separate_components_and_reject_cut_masks(self):
        import numpy as np
        from unittest.mock import Mock
        from dmf.vision.bench_g4_sites import phase_measure
        from dmf.vision.live_array_sites import SPANNING
        pic=np.zeros((624,624,3),np.uint8)
        atlas=np.zeros((512,512),np.uint8)
        atlas[42:86,42:86]=255;atlas[42:86,128+42:128+86]=255
        atlas[:43,128+64]=255
        pred=Mock()
        pred.predict_batch.side_effect=[[pic[:,:,0]],[atlas]]
        _,s,hint,skipped=phase_measure(pic,pic,np.eye(3),pred,({},{22:P,24:P}),targets=(22,24))
        self.assertEqual((s[22],s[24]),(P,SPANNING))
        self.assertEqual(skipped,set())
        pred.predict_batch.side_effect=[[pic[:,:,0]]]
        _,s,_,skipped=phase_measure(pic,pic,np.eye(3),pred,({},{22:P,24:P}),deadline=0)
        self.assertEqual((s[22],s[24]),(UNKNOWN,UNKNOWN))
        self.assertEqual(skipped,{22,24})

    def test_staggered_local_windows_expire_and_revoke(self):
        g=PhaseSites();ids=(22,24);ctx=('run',3);dom=('cam',1)
        def frame(k,values,hints=None,context=ctx):
            ns=k*125_000_000
            g.add(context,dom,ids,k,ns,ns,0,values,hints or dict.fromkeys(ids,P))
            return g.ready_sites(context,dom,ns)
        for k in range(1,5):self.assertFalse(frame(k,{22:P,24:P} if k>1 else {22:P}))
        self.assertEqual(frame(5,{22:P,24:P}),{22})
        self.assertEqual(frame(6,{24:P}),set(ids))
        self.assertEqual(frame(7,{24:P},{22:CLEAR,24:P}),{24})
        self.assertFalse(frame(8,{22:P,24:UNKNOWN},context=('run',4)))
        self.assertFalse(g.ready_sites(ctx,dom,1_300_000_000))

    def test_duplicate_frames_gaps_and_old_results_cannot_count(self):
        g=PhaseSites()
        for k in (1,2,3,3,6,7,8,9):
            ns=k*125_000_000
            g.add('r','d',(22,),k,ns,ns,0,{22:P},{22:P})
            self.assertFalse(g.ready_sites('r','d',ns))
        g.add('r','d',(22,),10,1_250_000_000,1_550_000_000,0,{22:P},{22:P})
        self.assertFalse(g.ready_sites('r','d',1_550_000_000))

    def test_square_choices_dont_wrap_and_endpoints_determine_or_disambiguate(self):
        self.assertEqual(four_cell_choices(190,211),[(190,191,211,210)])
        self.assertEqual(len(four_cell_choices(190,191)),2)
        self.assertEqual(four_cell_choices(20,21),[])
