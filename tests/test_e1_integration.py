import json
import unittest
import numpy as np
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS

from dmf.vision.e1_session import classify, SessionLog, ObservationStep
from dmf.vision.registered_evidence import RegisteredFootprint
from dmf.vision.task_regions import TaskBinding
from dmf.vision.shadow_barrier import Contact


class E1Tests(unittest.TestCase):
    def test_no_provisional_positive_or_threshold_guess(self):
        px = NS(on_b=30,c_outer=45,c_inner=0,c_front_patch=0)
        self.assertEqual(classify(px,None), Contact.UNCERTAIN)
        self.assertEqual(classify(px,4), Contact.UNCERTAIN)
        px.c_inner=15
        self.assertEqual(classify(px,4), Contact.UNCERTAIN)
        px.c_front_patch=8
        self.assertEqual(classify(px,None), Contact.UNCERTAIN)
        self.assertEqual(classify(px,4), Contact.SUFFICIENT)
        px.c_outer=0
        self.assertEqual(classify(px,4), Contact.NONE)
        self.assertEqual(classify(None,4), Contact.UNCERTAIN)

    def test_journal_flush_and_never_overwrite(self):
        with TemporaryDirectory() as tmp:
            dest=Path(tmp)/"step"
            j=SessionLog(dest)
            j.put(dict(kind="hold",control_output=False))
            j.close()
            self.assertEqual(json.loads((dest/"observations.jsonl").read_text())["kind"],"hold")
            with self.assertRaises(FileExistsError):
                SessionLog(dest)

    def test_two_tracks_slow_fast_retraction_silence_and_no_release(self):
        field=NS(corners=((0,0),(400,0),(400,400),(0,400)),pitch=20)
        polys={}
        for j in range(1,421):
            y,x=divmod(j-1,20);x*=20;y*=20
            polys[j]=[(x+1,y+1),(x+18,y+1),(x+18,y+18),(x+1,y+18)]
        g=RegisteredFootprint(TaskBinding(polys,(400,400),"live","fixture"),capture_epoch=1,uncertainty_px=1)
        clock=[0];roster={k:object() for k in ("D1","D2")}
        routes=((22,42,62),(32,52,72))
        with TemporaryDirectory() as folder:
            s=ObservationStep(field,routes,2,Path(folder)/"run",epoch=1,start_ns=0,timeout_s=5,
                              clock=lambda:clock[0],geometry=g,min_patch=2,rule="unit_fixture")
            try:
                s.receipts.emit(dict(event="initial_state",state_known=True,active_ids=[22,32],pending_request_ids=[]))
                def feed(i, tips, *, second_state="following"):
                    ns=i*125_000_000;clock[0]=ns+5_000_000
                    p=NS(video_id="live",image_bgr=np.zeros((400,400,3),np.uint8),capture_key=(1,i),
                         timing=NS(receive_perf_counter_ns=ns,sensor_offset_x=0,sensor_offset_y=0,recording_path=None))
                    view=[]
                    for j,(name,tip) in enumerate(zip(roster,tips)):
                        x=30+j*200;mask=np.zeros((70,20),np.uint8);mask[7:tip-20,7:13]=255;h=tip-27
                        part=dict(component_id=1,bbox_xywh=(x-3,27,6,h),area_px=6*h,centroid_px=(x-.5,27+(h-1)/2))
                        view.append(NS(region_id=name,packet=p,data_valid=True,components=[part],mask=mask,
                                       roi=(x-10,20,20,70)))
                    s.observe(view,{"D1":"following","D2":second_state},field,roster)
                feed(1,(33,33))
                s.receipts.emit(dict(event="transaction_requested",request_id="r"))
                s.receipts.emit(dict(event="applied",request_id="r",sequence=7,host_perf_counter_ns=175_000_000,
                                     changes={22:0,32:0,42:1,52:1}))
                for i in range(2,7):feed(i,(68,52))
                self.assertEqual(s.gate.confirmed,{"D1"})
                self.assertFalse(s.gate.ready)
                for i in range(7,12):feed(i,(52,68))
                self.assertEqual(s.gate.confirmed,{"D2"})
                for i in range(12,17):feed(i,(68,68))
                self.assertTrue(s.gate.ready)
                self.assertEqual([r["source_release"] for r in s.rows],["occupied","occupied"])
                clock[0]+=251_000_000;s.tick()
                self.assertFalse(s.gate.ready)
                feed(20,(68,68),second_state="uncertain")
                self.assertFalse(s.gate.ready)
                self.assertIn("D2",s.quarantine)
                clock[0]=5_000_000_000;s.tick();self.assertTrue(s.blocked)
            finally:s.close()
            rows=[json.loads(v) for v in (s.log.path/"observations.jsonl").read_text(encoding="utf8").splitlines()]
            events=[r["event"]["kind"] for r in rows if r["kind"]=="event"]
            self.assertIn("GroupRevoked",events);self.assertIn("ProtectivePause",events)
            self.assertNotIn("Update",events);self.assertNotIn("ResourceReleased",events)
            self.assertTrue(all((s.log.path/d["mask"]).is_file() for r in rows if r["kind"]=="observation" for d in r["rows"]))
