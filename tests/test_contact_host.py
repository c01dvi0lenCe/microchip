import csv
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import numpy as np

from controllers.contact_trial import attach_avi, finish, setup_contact, start, write_events
from dmf.recording import ElectrodeEventStream
from dmf.vision.contact_geometry import validate_routes
from dmf.vision.contact_trial import ContactTrial


class HostContactTests(unittest.TestCase):
    def setUp(self):
        self.field=Obj(corners=[(0,0),(400,0),(400,400),(0,400)],pitch=20)
        self.image=np.zeros((400,400,3),np.uint8)
        self.routes=[(22,42,62),(28,48,49)]
        with patch('dmf.vision.contact_trial.ContactGeometry') as geo:
            geo.return_value.levels=[20,25,30]
            geo.return_value.measure.side_effect=lambda im,org,body:(1,3,int(body.sum()>=8),0)
            self.trial=ContactTrial(self.field,self.routes,2,self.image)
        self.d=Obj(footprint=self.field)
        self.app=Obj(_contact_setup=(self.d,self.trial),electrode_event_stream=ElectrodeEventStream())
        self.session=dict(video=Path('sample.avi'),data={},detector=self.d)
        start(self.app,self.session)
        self.trial.receipts.emit(dict(event='initial_state',state_known=True,active_ids=[22,28],pending_request_ids=[]))
        self.feed(0);self.feed(1)
        self.assertEqual(self.trial.bound,{22:'D1',28:'D2'})

    def ack(self):
        self.trial.receipts.emit(dict(event='transaction_requested',request_id='r'))
        self.trial.receipts.emit(dict(event='applied',sequence=44,request_id='r',changes={22:0,42:1,28:0,48:1},
                                      host_perf_counter_ns=210_000_000))

    def feed(self,i,contact=(False,False),late=False,epoch=1,path='sample.avi'):
        ns=1_000_000+i*125_000_000
        p=Obj(image_bgr=self.image,capture_key=(epoch,i),timing=Obj(recording_path=path,receive_perf_counter_ns=ns))
        view=[]
        for j,a in enumerate((22,28)):
            x=(a-1)%20*20;y=(a-1)//20*20
            w=3 if contact[j] else 2
            m=np.zeros((20,20),np.uint8);m[6:9,6:6+w]=255
            part=dict(centroid_px=(x+7,y+7),component_id=1,bbox_xywh=(x+6,y+6,w,3),area_px=w*3)
            view.append(Obj(packet=p,region_id='D'+str(j+1),data_valid=True,roi=(x,y,20,20),mask=m,components=[part]))
        states={'D1':'following','D2':'following'}
        return self.trial.observe(view,states,self.field,states,clock=lambda:ns+(251_000_000 if late else 10_000_000))

    def test_each_drop_and_fresh_same_frame_barrier(self):
        self.ack()
        for i in range(2,7):self.feed(i,(True,False))
        for i in range(7,12):self.feed(i,(False,True))
        self.assertFalse(self.trial.completed)
        for i in range(12,17):self.feed(i,(True,True))
        finish(self.app,self.session)
        events=self.session['data']['contact_trial']['events']
        self.assertEqual([e['sdk'] for e in events],[2,6,7,11,16])
        self.assertEqual(events[-1]['event'],'group_would_advance')
        self.assertFalse(any(e['control_output'] for e in events))
        self.assertEqual(self.app.electrode_event_stream.listeners,[])
        self.assertIsNone(self.d.contact_trial)

    def test_no_ack_stale_gap_batch_and_wrong_recording(self):
        self.assertEqual(self.feed(2,(True,True)),[])
        self.ack()
        for i in (3,4,6):self.feed(i,(True,True))
        self.feed(7,(True,True),late=True)
        self.feed(8,(True,True),path='previous.avi')
        self.feed(9,(True,True));self.feed(10,(True,True),epoch=2)
        self.assertTrue(self.trial.invalid);self.assertFalse(self.trial.completed)
        self.assertEqual({e['event'] for e in self.trial.events},{'first_contact'})

    def test_conflicting_routes_and_terminal(self):
        for routes in [[(1,2)],[(20,21,22)],[(1,2,1)],[(1,2,3),(22,23,24)]]:
            with self.assertRaises(ValueError):validate_routes(routes)

    def test_missing_middle_frame_not_reported_as_complete_avi(self):
        e=dict(event='continuous_confirmation',capture_epoch=1,sdk=8,first_sdk=4,capture_ns=80,decision_ns=100)
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/'timestamps.csv'
            p.write_text('video_frame_index,sdk_frame_number,capture_epoch,host_receive_perf_counter_ns\n'
                         '0,4,1,40\n1,6,1,60\n2,7,1,70\n3,8,1,80\n',encoding='utf8')
            attach_avi({'events':[e]},p)
            self.assertEqual(e['avi_frame'],3);self.assertFalse(e['avi_window_complete'])
            out=p.with_name('result.csv');write_events(out,[e])
            with out.open(encoding='utf-8-sig') as f:self.assertEqual(next(csv.DictReader(f))['avi_frame'],'3')


class ContactGuiTests(unittest.TestCase):
    def test_tk_reference_overlay_and_readonly_session(self):
        root=tk.Tk();root.withdraw()
        try:
            field=Obj(corners=((20,20),(420,20),(420,420),(20,420)),pitch=20,roi=(0,0,440,440))
            d=Obj(footprint=field,scene_count=3)
            im=np.full((440,440,3),90,np.uint8)
            for x in range(21,421,20):
                for y in range(21,421,20):im[y:y+18,x:x+18]=(53,85,137)
            p=Obj(image_bgr=im,capture_key=(1,3),timing=Obj(receive_perf_counter_ns=500))
            app=Obj(_vision_detector=d,_latest_camera_packet=p,camera_recording=False,_recording_vision=None,
                    root=root,log=lambda m:None,electrode_event_stream=ElectrodeEventStream())
            with patch('controllers.contact_trial.simpledialog.askstring',return_value='22-42-62'), \
                 patch('controllers.contact_trial.simpledialog.askinteger',return_value=3), \
                 patch('controllers.contact_trial.messagebox.showerror') as error:
                setup_contact(app)
                end=time.monotonic()+5
                while not root.winfo_children() and time.monotonic()<end:
                    root.update();time.sleep(.01)
                error.assert_not_called()
                win=root.winfo_children()[0]
                btn=next(w for w in win.winfo_children() if w.winfo_class()=='TButton')
                btn.invoke()
            session=dict(video=Path('read-only.avi'),data={},detector=d)
            start(app,session);finish(app,session)
            summary=session['data']['contact_trial']
            self.assertEqual(summary['reference_capture']['sdk'],3)
            self.assertEqual(summary['events'],[]);self.assertFalse(summary['control_output'])
        finally:root.destroy()
