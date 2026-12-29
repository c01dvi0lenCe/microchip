import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from types import SimpleNamespace
import numpy as np

from dmf.experiment.mvs_camera import MvsCamera
from dmf.vision.shadow_step import ShadowStep,StepReceipts
from dmf.recording import ElectrodeEventStream
from controllers.shadow_trial import avi_evidence


class ProfileTests(unittest.TestCase):
    def test_configure_and_restore_in_device_order(self):
        dev=MvsCamera.__new__(MvsCamera)
        dev.camera=Mock()
        dev.camera.MV_CC_SetBoolValue.return_value=dev.camera.MV_CC_SetFloatValue.return_value=0
        dev._get_int=Mock(side_effect=[5472,3648])
        dev._get_enum=Mock(side_effect=[2,0])
        dev._get_bool=Mock(side_effect=[False,True])
        dev._get_float=Mock(side_effect=[19.25,8.,7.9995])
        dev._configure_acquisition(dict(continuous_acquisition=True,acquisition_fps=8,required_size=[5472,3648]))
        dev._restore_acquisition()
        self.assertEqual([(m[0],m.args[-1]) for m in dev.camera.mock_calls],
                         [('MV_CC_SetBoolValue',True),('MV_CC_SetFloatValue',8),
                          ('MV_CC_SetFloatValue',19.25),('MV_CC_SetBoolValue',False)])

    def test_no_silent_fallback_to_wrong_actual_rate(self):
        dev=MvsCamera.__new__(MvsCamera);dev._get_enum=Mock(side_effect=[2,0])
        dev._get_bool=Mock(return_value=True);dev._get_float=Mock(side_effect=[8.,8.,19.25])
        with self.assertRaisesRegex(RuntimeError,'fps'):
            dev._configure_acquisition(dict(continuous_acquisition=True,acquisition_fps=8))


class ProposalTests(unittest.TestCase):
    def setUp(self):
        self.s=ShadowStep([(0,0),(400,0),(400,400),(0,400)],1,2,6,
            dict(eta_arr=.75,arrival_frames=5,arrival_duration_s=.25,arrival_max_centroid_span_mm=.5))
        self.s.receipts.emit(dict(event='initial_state',state_known=True,active_ids=[1],
            pending_request_ids=[],host_perf_counter_ns=1))

    def feed(self,i,move=False,*,fresh=True,cohort=False,wrong_id=False,tail=False,neighbor=False):
        ns=(i+1)*125_000_000
        p=SimpleNamespace(capture_key=(1,i),timing=SimpleNamespace(receive_perf_counter_ns=ns))
        group=[]
        for j,cell in enumerate([2 if move else 1,5 if not neighbor else 6,9,13,17,19]):
            x=(cell-1)*20
            offset=-12 if tail and j==0 and move else 0
            mask=np.zeros((20,40),np.uint8);mask[5:15,15+offset:25]=255
            part=dict(component_id=1,centroid_px=(x+9.5+offset/2,9.5),area_px=(10-offset)*10,
                      bbox_xywh=(x+5+offset,5,10-offset,10))
            group.append(SimpleNamespace(packet=p,region_id=str(j) if not (wrong_id and j==1) else 'new',
                scene_complete=not cohort,data_valid=True,components=(part,),roi=(x-10,0,40,20),mask=mask))
        self.s.observe(group,{r.region_id:'following' for r in group},fresh,lambda:ns+10_000_000)

    def ack(self):
        self.s.receipts.emit(dict(event='applied',sequence=7,request_id='cmd',changes={1:0,2:1},
                                 host_perf_counter_ns=650_000_000))

    def test_requires_ack_and_five_complete_original_frames(self):
        for i in range(5):self.feed(i)
        self.assertEqual(self.s.mover,'0')
        self.feed(5,True);self.assertIsNone(self.s.proposal)
        self.ack()
        for i in (6,7,9,10,11,12):self.feed(i,True)
        self.assertIsNone(self.s.proposal)
        self.feed(13,True)
        self.assertEqual((self.s.proposal['first_sdk'],self.s.proposal['last_sdk']),(9,13))
        self.assertFalse(self.s.proposal['control_output'])

    def test_bad_groups_do_not_complete(self):
        for flag in ('fresh','cohort','wrong_id','tail','neighbor'):
            with self.subTest(flag=flag):
                self.setUp()
                for i in range(5):self.feed(i)
                self.ack()
                for i in range(5,12):self.feed(i,True,**{flag:flag!='fresh'})
                self.assertIsNone(self.s.proposal)
                self.assertEqual(self.s.invalid,flag in ('wrong_id','neighbor'))
        self.s.receipts.emit(dict(event='state_unknown',host_perf_counter_ns=1_000_000_000))
        self.feed(26,True);self.assertTrue(self.s.invalid)

    def test_avi_window_must_be_present_once_and_consecutive_in_same_epoch(self):
        for i in range(5):self.feed(i)
        self.ack()
        for i in range(5,10):self.feed(i,True)
        proposal=self.s.proposal
        rows=[(1,i,12+i,(i+1)*125_000_000) for i in range(10)]
        with TemporaryDirectory() as d:
            path=Path(d)/'frames.csv'
            def check(data):
                with path.open('w',newline='') as file:
                    w=csv.writer(file);w.writerow(('capture_epoch','sdk_frame_number','video_frame_index','host_receive_perf_counter_ns'))
                    w.writerows(data)
                return avi_evidence(path,proposal)
            self.assertEqual(check(rows),dict(first_frame_index=17,last_frame_index=21,index_base=0))
            self.assertIsNone(check(rows[:7]+rows[8:]))
            self.assertIsNone(check(rows+[rows[-1]]))
            self.assertIsNone(check(rows[:-1]+[(2,*rows[-1][1:])]))

    def test_previous_acks_are_known_only_for_observed_electrodes(self):
        source=ElectrodeEventStream()
        source.emit(dict(event='applied',changes={1:True},request_id='a',sequence=2,host_perf_counter_ns=1))
        receipts=StepReceipts(1,2);source.subscribe(receipts.emit)
        self.assertEqual(receipts.snapshot()[3:5],(True,None))
        source.emit(dict(event='applied',changes={2:False},request_id='b',sequence=3,host_perf_counter_ns=2))
        self.assertEqual(receipts.snapshot()[3:5],(True,False))
        source.emit(dict(event='state_unknown',host_perf_counter_ns=3))
        late=StepReceipts(1,2);source.subscribe(late.emit)
        self.assertEqual(late.snapshot()[3:5],(None,None))
