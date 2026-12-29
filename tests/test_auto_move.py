import csv
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from dmf.vision.auto_move import MovingField, locate_field, bodies
from dmf.vision.contracts import FramePacket,FrameTiming
from dmf.vision.auto_detector import AutoMoveDetector
from dmf.vision.recording_segment import RecordingSegment


def board(drops=()):
    im=np.full((680,840,3),190,np.uint8)
    cv2.rectangle(im,(200,140),(600,540),(53,85,137),-1)
    for i in range(21):
        cv2.line(im,(200+i*20,140),(200+i*20,540),(68,99,155),1)
        cv2.line(im,(200,140+i*20),(600,140+i*20),(68,99,155),1)
    for u,v in drops:cv2.circle(im,(u,v),10,(4,4,4),-1)
    im.flags.writeable=False
    return im


class Predictor:
    device='fake';batch_size=1;manifest={}
    def predict_batch(self,ims):return [np.uint8(im[:,:,2]<18)*255 for im in ims]


class AutoMoveTests(unittest.TestCase):
    def test_geometry_empty_nonperiodic_and_off_array_distractors(self):
        f=locate_field(board());self.assertIsNotNone(f)
        self.assertAlmostEqual(f.pitch,20,delta=1)
        self.assertTrue(f.on_array((190,270)))  # Small outlet adjoining row 7.
        self.assertFalse(f.on_array((150,270))) # Reservoir pool.
        self.assertIsNone(locate_field(np.zeros_like(board())))
        plain=board().copy();plain[140:541,200:601]=(53,85,137)
        self.assertIsNone(locate_field(plain))
        def part(x,y,w,h,a):
            return dict(centroid_px=(x,y),bbox_xywh=(x-w//2,y-h//2,w,h),area_px=a)
        ps=[part(300,300,17,17,240),part(150,270,21,21,315),part(410,250,59,8,200)]
        self.assertEqual(list(bodies(ps,f,f.roi)),ps[:1])
        state=MovingField();state.field=f
        self.assertFalse(state.discover([ps[0]]*9,8));self.assertFalse(state.tracks)
        state.discover([ps[0]],2)
        self.assertFalse(state.discover([part(380,300,17,17,240),part(440,360,17,17,240)],2))
        self.assertEqual(list(state.tracks),['D1'])

    def test_bootstrap_zero_one_three_and_no_duplicate_ids_across_clips(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);d=AutoMoveDetector(Predictor,root/'session',clock_policy='replay',
                                              max_task_age_s=5,save_masks=False)
            i=0
            def tick(drops,t,epoch=1,vid=None):
                nonlocal i
                im=board(drops)
                p=FramePacket('live',i,t,'sample',im,FrameTiming(i if epoch==1 else i%100,
                    receive_perf_counter_ns=time.perf_counter_ns(),capture_epoch=epoch,
                    recording_path=str(vid) if vid else None))
                i+=1;self.assertTrue(d.submit(p))
                until=time.monotonic()+4
                while d.processed_generation<d.generation:
                    self.assertFalse(d.error);self.assertLess(time.monotonic(),until);time.sleep(.002)
                result=d.poll_view()
                if result:self.assertTrue(all(r.packet is p for r in result[0]))
                return result
            A=(270,230);B=(450,290);C=(350,440)
            try:
                tick([],0);self.assertFalse(d.field_state.tracks)
                tick([A],2.1);tick([A],2.15);v=tick([A],2.20)
                self.assertEqual(v[1],{'D1':'following'})
                for n in range(1,37):tick([A],2.2+.05*n)
                for t in (4.3,4.35,4.4,4.45):v=tick([A,B,C],t)
                self.assertEqual(v[1],{k:'following' for k in ('D1','D2','D3')})
                for epoch in (2,3):
                    video=root/f'{epoch}.avi'
                    clip=RecordingSegment(video.with_suffix('.detection'),d);d.recording_segment=clip
                    base=4.4+.2*epoch
                    v=tick([A,B,C],base,epoch,video);self.assertFalse(any(r.components for r in v[0]))
                    v=tick([A,B,C],base+.05,epoch,video);self.assertEqual(set(v[1].values()),{'following'})
                    d.recording_segment=None;self.assertEqual(clip.finish(video),[])
                    with (clip.output/'regions.csv').open() as fp:rows=list(csv.DictReader(fp))
                    self.assertEqual({r['capture_epoch'] for r in rows},{str(epoch)})
                    self.assertTrue(all((clip.output/r['mask_path']).is_file() for r in rows))
                    events=(clip.output/'events.csv').read_text()
                    self.assertIn('auto_group',events);self.assertIn('move_observation',events)
                    self.assertFalse(json.loads((clip.output/'manifest.json').read_text())['control_output'])
                self.assertEqual(d.scan_completed,0)
            finally:d.stop();d.worker.join(5)

    def test_no_selection_controls_and_detection_starts_only_on_explicit_click(self):
        import queue
        import tkinter as tk
        from types import SimpleNamespace
        from app_controller import STM32MatrixController
        rt=tk.Tk();rt.withdraw();a=STM32MatrixController(rt,operator_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                a.vision_package_var.set(tmp);a._vision_output_root=Path(tmp)
                self.assertFalse(any(hasattr(a,n) for n in ('btn_link','btn_watch','btn_outlet')))
                a.camera_running=True;a._hardware_first_frame=True;a._hardware_camera_queue=queue.Queue()
                a._hardware_camera_source=SimpleNamespace(device_snapshot={})
                a._hardware_camera_queue.put(FramePacket('live',0,.1,'host',board(),FrameTiming(0)))
                with patch('dmf.vision.native_inference.NativeTileG4Predictor',return_value=Predictor()), \
                     patch.object(a.electrode_transactions,'apply_changes') as tx:
                    a._poll_hardware_camera();self.assertIsNone(a._vision_detector)
                    a.btn_readonly_detection.invoke()
                    self.assertIsInstance(a._vision_detector,AutoMoveDetector)
                    self.assertFalse(a.camera_recording);tx.assert_not_called()
                    self.assertEqual(str(a.visual_start_button['state']),'disabled')
            finally:
                if a._vision_detector:a._vision_detector.stop();a._vision_detector.worker.join()
                a._hardware_camera_source=None;a.camera_running=False;a.on_close()

    def test_two_old_ids_cannot_both_claim_a_shared_outline(self):
        from dataclasses import dataclass
        @dataclass
        class Region:
            region_id:str;roi:tuple;packet:FramePacket;components:tuple;data_valid:bool=True
        im=board();field=MovingField();field.field=locate_field(im)
        def part(x,w=19,area=275):
            return dict(centroid_px=(x,320),bbox_xywh=(x-w//2,310,w,20),area_px=area)
        a,b=part(300),part(332);shared=part(316,40,548)
        field.discover([a,b],8)
        def feed(i,per):
            packet=FramePacket('live',i,.05*i,'test',im)
            return field.follow([Region(k,t.region.roi,packet,per[k]) for k,t in field.tracks.items()])
        for i in range(2):v,s=feed(i,{'D1':(a,), 'D2':(b,)})
        self.assertEqual(set(s.values()),{'following'})
        v,s=feed(2,{'D1':(shared,), 'D2':(shared,)})
        self.assertEqual(set(s.values()),{'uncertain'});self.assertFalse(any(r.components for r in v))
        field.tracks.clear();field.discover([shared],8,anonymous=True)
        for i in (3,4):v,s=feed(i,{'D3':(shared,)})
        self.assertEqual(s,{'D3':'unassociated'});self.assertTrue(v[0].components)

    def test_sparse_observations_are_display_only_and_lateness_is_not_disappearance(self):
        from dmf.vision.priority_vision import RegionObservation
        im=board();field=MovingField();field.field=locate_field(im)
        body=dict(centroid_px=(300,320),bbox_xywh=(291,310,19,20),area_px=275)
        field.discover([body],8);track=field.tracks['D1']
        def feed(sdk,t,valid=True,parts=(body,),epoch=1):
            p=FramePacket('live',sdk,t,'test',im,FrameTiming(sdk,capture_epoch=epoch))
            r=RegionObservation('D1',0,'pixel_observation',p,None,track.region.roi,parts,1,
                0,0,0,'test',1,0,valid,'',False)
            v,s=field.follow([r])
            self.assertFalse(v[0].control_eligible or v[0].identity_verified)
            return s['D1']
        self.assertEqual(feed(10,1.),'reconfirm')
        self.assertEqual(field.preview_candidates,{'D1':body})
        self.assertEqual(feed(13,1.15),'following')
        self.assertEqual(feed(12,1.18),'uncertain')
        self.assertEqual(track.last,(1,13,1.15))
        for i in range(14,20):self.assertEqual(feed(i,1.15+(i-13)*.05,False),'unavailable')
        self.assertEqual(track.missed,0);self.assertFalse(field.preview_candidates)
        self.assertEqual(feed(20,1.5),'reconfirm')
        self.assertEqual(feed(21,1.6,parts=()),'uncertain')
        self.assertEqual(feed(23,1.7),'reconfirm')
        self.assertEqual(feed(25,1.8),'following')
        self.assertEqual(feed(0,1.85,epoch=2),'reconfirm')

    def test_inflight_preview_only_shows_isolated_fresh_bodies_without_id(self):
        import threading
        from dataclasses import replace
        from dmf.vision.task_regions import TaskRegion
        from dmf.vision.priority_vision import RegionObservation
        im=board();p=FramePacket('live',10,.5,'test',im)
        d=AutoMoveDetector.__new__(AutoMoveDetector)
        d.footprint=locate_field(im);d.condition=threading.Condition()
        d.partial_token=None;d.group_generation=10
        d.regions={str(i):TaskRegion(str(i),(240+i*50,290,40,40)) for i in range(5)}
        def result(i):
            x,y,w,h=d.regions[str(i)].roi
            b=dict(centroid_px=(x+20,y+20),bbox_xywh=(x+12,y+12,17,17),area_px=210)
            return RegionObservation(str(i),0,'pixel_observation',p,None,(x,y,w,h),(b,),1,
                0,0,0,'test',1,0,True,'',False)
        d.group_parts={'0':result(0),'1':replace(result(1),data_valid=False)}
        partial=d.poll_partial_preview()
        self.assertEqual([r.region_id for r in partial],['0'])
        self.assertIs(partial[0].packet,p);self.assertFalse(partial[0].components or partial[0].control_eligible)
        self.assertIsNotNone(partial[0].preview_candidate);self.assertFalse(d.poll_partial_preview())
        d.regions['4']=TaskRegion('4',d.regions['0'].roi)
        d.group_parts['2']=result(2)
        self.assertEqual([r.region_id for r in d.poll_partial_preview()],['2'])
        self.assertEqual(len(d.group_parts),3)

    def test_large_groups_rotate_first_served_without_splitting_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=AutoMoveDetector(Predictor,Path(tmp)/'run',clock_policy='replay',max_task_age_s=5,save_masks=False)
            im=board([(260,200),(350,210),(440,250),(270,315),(370,380),(460,420)])
            first=[]
            try:
                for i in range(6):
                    p=FramePacket('replay',i,.05*i,'test',im)
                    self.assertTrue(d.submit(p));end=time.monotonic()+4
                    while d.processed_generation<d.generation:
                        self.assertFalse(d.error);self.assertLess(time.monotonic(),end);time.sleep(.002)
                    group,_=d.poll_view()
                    self.assertEqual(len(group),6);self.assertTrue(all(r.packet is p for r in group))
                    first.append(group[0].region_id)
                self.assertEqual(len(set(first)),6)
            finally:d.stop();d.worker.join(5)

    def test_24_drops_have_fair_cohorts_not_a_fake_whole_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            d=AutoMoveDetector(Predictor,Path(tmp)/'run',clock_policy='replay',max_task_age_s=5,save_masks=False)
            im=board([(245+55*c,180+80*r) for r in range(4) for c in range(6)])
            self.assertIsNotNone(locate_field(im))
            untextured=im.copy()
            untextured[140:541,200:601]=(53,85,137)
            for r in range(4):
                for c in range(6):cv2.circle(untextured,(245+55*c,180+80*r),10,(4,4,4),-1)
            self.assertIsNone(locate_field(untextured))
            seen=set()
            try:
                for i in range(8):
                    p=FramePacket('crowded',i,i/8,'test',im)
                    self.assertTrue(d.submit(p));end=time.monotonic()+5
                    while d.processed_generation<d.generation:
                        self.assertFalse(d.error);self.assertLess(time.monotonic(),end);time.sleep(.002)
                    group,_=d.poll_view()
                    self.assertEqual(len(group),6)
                    self.assertTrue(all(r.packet is p and r.scene_count==24 and not r.scene_complete for r in group))
                    seen.update(r.region_id for r in group)
                self.assertEqual(len(seen),24)
            finally:d.stop();d.worker.join(5)
