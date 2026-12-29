from dataclasses import replace
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
import numpy as np

from dmf.vision.shadow_barrier import Contact
from dmf.vision.single_execution import FixedPath
from dmf.vision.single_transport import SingleStepSeries,SpatialSample,TransportGeometry
from validation.single_bc_bench import exercise
from dmf.vision.e1_session import ObservationStep
from dmf.vision.registered_evidence import RegisteredFootprint
from dmf.vision.task_regions import TaskBinding


class SpatialTests(unittest.TestCase):
    def test_whole_electrode_denominator_and_native_sensor_origin(self):
        polys={i:[[x,1],[x+9,1],[x+9,10],[x,10]] for i,x in [(1,1),(2,11)]}
        g=TransportGeometry(polys,(40,40),np.diag([.1,.1,1.]),{1:(.55,.55),2:(1.55,.55)})
        body=np.ones((4,10),bool);f=g.measure(body,(7,3),1,2)
        self.assertEqual((f.x_px,f.y_px,f.area_px,f.area_b_px,f.on_a_px,f.on_b_px),(11.5,4.5,40,100,16,24))
        self.assertTrue(f.in_b);self.assertAlmostEqual(f.rho_b,.24);self.assertAlmostEqual(f.eta_b,.60)
        self.assertAlmostEqual(f.eta_a,.40);self.assertAlmostEqual(f.progress,.60)
        self.assertAlmostEqual(f.d_b_mm,np.hypot(.4,.1))
        self.assertIsNone(g.measure(body,(-1,3),1,2))


class StepTests(unittest.TestCase):
    def setUp(self):
        self.f=SpatialSample(11.,4.,1.,1.,100,120,20,75,.625,.2,.75,.1,.95,True)
        self.s=SingleStepSeries("step","D1",(1,2,3),1)
    def obs(self,n,*,f=True,contact=Contact.NONE,safe=True,age=1,source=None):
        ns=n*125_000_000
        return self.s.observe(n,ns,ns+age,self.f if f is True else f,contact,{1,2},in_step=True,safe=safe,source=source)
    def test_b_without_c_or_source_release(self):
        for n in range(1,6):r=self.obs(n)
        self.assertEqual(r["state"],"Arrived");self.assertTrue(r["switch_b"])
        self.assertFalse(r["switch_c"]);self.assertEqual(r["source_status"],"occupied")
    def test_c_without_b_or_safe_permission(self):
        f=replace(self.f,eta_b=.5,in_b=False)
        for n in range(1,6):r=self.obs(n,f=f,contact=Contact.SUFFICIENT,safe=False)
        self.assertTrue(r["c_confirmed"]);self.assertFalse(r["b_confirmed"]);self.assertFalse(r["switch_c"])
        self.assertTrue(self.obs(6,f=f,contact=Contact.SUFFICIENT)["switch_c"])
        self.assertFalse(self.obs(7,f=f,contact=Contact.UNCERTAIN)["switch_c"])
    def test_reset_and_null_on_stale_duplicate_area_unknown_identity(self):
        for n in range(1,5):self.obs(n)
        self.assertEqual(self.obs(6)["b_frames"],1)
        for r in (self.obs(6),self.obs(7,age=251_000_000),self.obs(8,f=None),self.obs(9,source=("old","D1",1))):
            self.assertEqual(r["state"],"Unknown");self.assertIsNone(r["eta_b"]);self.assertFalse(r["switch_selected"])
        self.obs(10);r=self.obs(11,f=replace(self.f,area_px=300))
        self.assertFalse(r["valid"]);self.assertIsNone(r["x_px"])
    def test_centroid_stability_and_retraction(self):
        for n in range(1,7):r=self.obs(n,f=replace(self.f,x_mm=n%2))
        self.assertFalse(r["b_confirmed"])
        for n in range(7,12):r=self.obs(n)
        self.assertTrue(r["b_confirmed"]);self.assertFalse(self.obs(12,f=replace(self.f,eta_b=.1))["switch_b"])
        self.s.tick(2_000_000_000);self.assertIsNone(self.s.latest)
    def test_six_step_fake_and_terminal_without_c(self):
        for policy in ("B","C"):
            r=exercise(policy)
            self.assertEqual(r["task_state"],"complete")
            self.assertEqual(len([s for s in r["protocol"] if s.startswith("COMMIT")]),6)
            self.assertEqual(r["events"][-1]["kind"],"TerminalArrival")
            self.assertFalse(r["bench_observations"][-1]["c_confirmed"])
        self.assertEqual(exercise("B",missing_ack=True)["task_state"],"paused")
    def test_wrong_ack_old_context_stop_timeout_and_single_consumption(self):
        task=FixedPath((1,2,3),"D1",1,policy="B",timeout_ns=2_000_000_000)
        intent=task.start(1,baseline_ok=True);old=task.context;task.bind_sequence(intent,4)
        self.assertFalse(task.acknowledge(intent,5,"APPLIED",2));self.assertFalse(task.acknowledge(intent,4,"QUEUED",3))
        task.acknowledge(intent,4,"APPLIED",4)
        self.assertIsNone(task.observe(old,"D1",1,1,5,6,self.f,Contact.NONE,{2},safe=True))
        self.assertIsNone(task.series.latest)
        task.tick(3_000_000_000);self.assertEqual(task.state,"paused")
        self.assertIsNone(task.start(3_000_000_001,baseline_ok=True))


class LiveWiringTest(unittest.TestCase):
    def test_observer_to_csv_confirm_revoke_and_manual_ack(self):
        field=NS(corners=((0,0),(400,0),(400,400),(0,400)),pitch=20)
        polys={};centers={}
        for i in range(1,421):
            y,x=divmod(i-1,20);x*=20;y*=20
            polys[i]=[(x+1,y+1),(x+18,y+1),(x+18,y+18),(x+1,y+18)]
            centers[i]=((x+9.5)/10,(y+9.5)/10)
        geo=RegisteredFootprint(TaskBinding(polys,(400,400),"live","fixture"),capture_epoch=8,uncertainty_px=1)
        geo.transport=TransportGeometry(polys,(400,400),np.diag([.1,.1,1]),centers)
        image=np.zeros((400,400,3),np.uint8);roster={"D1":object()};clock=[0]
        with TemporaryDirectory() as tmp:
            sess=ObservationStep(field,[(22,42,62)],1,Path(tmp)/"obs",epoch=8,start_ns=0,
                timeout_s=5,clock=lambda:clock[0],geometry=geo)
            try:
                sess.receive_electrode_event(dict(event="initial_state",state_known=True,active_ids=[22],pending_request_ids=[]))
                for i,y in enumerate((30,33,38,43,48,49,50,50,50,50,50),1):
                    ns=i*125_000_000;clock[0]=ns+1
                    if i==2:
                        sess.receive_electrode_event(dict(event="transaction_requested",request_id="r"))
                        sess.receive_electrode_event(dict(event="applied",request_id="r",sequence=3,
                            host_perf_counter_ns=ns-2,changes={22:0,42:1}))
                    p=NS(image_bgr=image,video_id="live",capture_key=(8,i),timing=NS(capture_frame_id=i,
                        receive_perf_counter_ns=ns,sensor_offset_x=0,sensor_offset_y=0,recording_path="test.avi"))
                    m=np.zeros((70,20),np.uint8);m[y-25:y-15,5:15]=255
                    comp=dict(component_id=1,bbox_xywh=(25,y-5,10,10),area_px=100,centroid_px=(29.5,y-.5))
                    s=NS(packet=p,region_id="D1",components=[comp],roi=(20,20,20,70),mask=m,data_valid=True)
                    sess.observe([s],{"D1":"following"},field,roster)
                self.assertTrue(sess.single_row["switch_b"]);self.assertFalse(sess.single_row["switch_c"])
                clock[0]+=251_000_000;sess.tick();self.assertIsNone(sess.single_row)
            finally:sess.close()
            logs=[json.loads(v) for v in (sess.log.path/"observations.jsonl").read_text(encoding="utf8").splitlines()]
            events=[v["event"] for v in logs if v["kind"]=="single_event"]
            for e in ("BArrived","WouldSwitchB","WouldSwitchBRevoked"):self.assertIn(e,events)
            with (sess.log.path/"single_frames.csv").open(encoding="utf-8-sig") as f:rows=list(csv.DictReader(f))
            self.assertEqual(len(rows),11);self.assertEqual(rows[-1]["sdk"],"11")
            self.assertEqual(rows[-1]["b_confirmed"],"True")
            self.assertEqual([r["receipt"]["event"] for r in logs if r["kind"]=="observed_manual_transaction"],
                ["transaction_requested","applied"])
