import csv
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from controllers.dual_vision_display import DualVisionDisplayMixin
from dmf.vision.contracts import FramePacket, FrameTiming
from dmf.vision.priority_vision import PriorityVisionDetector
from dmf.vision.task_regions import TaskRegion


class SameFrameTests(unittest.TestCase):
    def test_summary_counts_regions_and_only_whole_consecutive_windows(self):
        from dmf.vision.session_review import recording_summary
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);video=folder/'trial.avi'
            (folder/'manifest.json').write_text(json.dumps(dict(same_frame_groups=True,regions=[{'region_id':s} for s in 'ABC'],
                scan_completed=0,inspection_enabled=False,input_overwrites_before_any_inference=0)))
            video.with_suffix('.recording.json').write_text(json.dumps(dict(continuity={
                'sdk_missing_between_received':0,'local_dropped_frames':0})))
            def save(p,rows):
                with p.open('w',newline='') as f:
                    w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
            source=[];regions=[];returns=[]
            for i in range(10):
                k=dict(capture_epoch=1,host_receive_perf_counter_ns=100_000_000+i*52_000_000)
                source.append(dict(**k,sdk_frame_number=i))
                for name in 'ABC':
                    regions.append(dict(**k,capture_identity=i,region_id=name,epoch=0,mask_path='m.png',data_valid=True,reason='fresh'))
                    if not (i==6 and name=='C'):
                        returns.append(dict(**k,sdk_frame_number=i,region_id=name,return_age_ms=30,fresh=True))
            save(video.with_suffix('.timestamps.csv'),source);save(folder/'regions.csv',regions);save(folder/'returns.csv',returns)
            stats=recording_summary(video,folder)
            self.assertEqual(stats['not_received_by_gui'],1)
            self.assertEqual(stats['timely_complete_group_frames'],9)
            self.assertEqual(stats['group_longest_consecutive_frames'],6)
            self.assertEqual(stats['disjoint_timing_windows'],1)

    def test_mixing_switch_does_not_join_evidence_across_one_and_two_rois(self):
        from dmf.vision.session_review import recording_summary
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp);video=folder/'mix.avi'
            phases={'separate':['left','right'],'joint':'mix'}
            video.with_suffix('.vision-session.json').write_text(json.dumps(dict(planned_mix_regions=phases)))
            video.with_suffix('.recording.json').write_text(json.dumps(dict(continuity={
                'sdk_missing_between_received':0,'local_dropped_frames':0})))
            (folder/'manifest.json').write_text(json.dumps(dict(same_frame_groups=True,regions=[dict(region_id='mix')],
                scan_completed=0,inspection_enabled=False,input_overwrites_before_any_inference=0)))
            source=[];regions=[];returns=[]
            for i,names in enumerate([['left'],['left','right'],['left','right'],['mix'],['mix'],['mix']]):
                k=dict(capture_epoch=1,host_receive_perf_counter_ns=100_000_000+i*65_000_000)
                source.append(dict(**k,sdk_frame_number=i))
                for name in names:
                    regions.append(dict(**k,capture_identity=i,region_id=name,epoch=0,mask_path='m.png',data_valid=True,reason='fresh'))
                    returns.append(dict(**k,sdk_frame_number=i,region_id=name,return_age_ms=22,fresh=True))
            for path,rows in [(video.with_suffix('.timestamps.csv'),source),(folder/'regions.csv',regions),(folder/'returns.csv',returns)]:
                with path.open('w',newline='') as f:
                    w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
            stats=recording_summary(video,folder)
            self.assertEqual(stats['timely_frames_by_mix_phase'],dict(separate=2,joint=3))
            self.assertEqual((stats['group_longest_consecutive_frames'],stats['disjoint_timing_windows']),(3,0))

    def test_three_watches_share_source_even_when_new_image_arrives_mid_group(self):
        started=threading.Event();release=threading.Event()
        class Predictor:
            device='fixture'
            def predict_batch(self,images):
                started.set();release.wait(3)
                return [np.full((512,512),255,np.uint8)]
        with tempfile.TemporaryDirectory() as tmp:
            rs=[TaskRegion(str(i),(i*64,0,64,64)) for i in range(3)]
            d=PriorityVisionDetector(Predictor,Path(tmp)/'run',rs,inspection_enabled=False,
                    same_frame_groups=True,clock_policy='replay',max_task_age_s=3)
            try:
                def submit(i):d.submit(FramePacket('camera',i,float(i),'replay',np.zeros((200,200,3),np.uint8)))
                submit(1);self.assertTrue(started.wait(2));self.assertEqual(d.poll_group(),())
                submit(2);release.set()
                end=time.monotonic()+4
                while d.group_completed<2 and time.monotonic()<end:time.sleep(.002)
                group=d.poll_group()
                self.assertEqual(len(group),3)
                self.assertTrue(all(r.packet is group[0].packet and r.packet.frame_id==2 for r in group))
                self.assertEqual(d.scan_completed,0)
            finally:release.set();d.finish();d.worker.join(4)
            with (d.output/'regions.csv').open() as f:rows=list(csv.DictReader(f))
            self.assertEqual([r['frame_id'] for r in rows],['1']*3+['2']*3)

    def test_group_timing_does_not_use_missing_stale_or_mixed_frames(self):
        names=['A','B','C'];rows=[]
        field=SimpleNamespace(set=lambda _:None,get=lambda:'原图')
        app=SimpleNamespace(_vision_last_regions=[SimpleNamespace(region_id=n) for n in names],
                _watch_run=None,vision_view_var=field,vision_status_var=field)
        det=SimpleNamespace(log=SimpleNamespace(append=lambda table,r:rows.append(r)))
        begin=time.perf_counter_ns()
        from unittest.mock import patch
        def feed(i,*,bad=False,mixed=False):
            ns=begin+i*52_000_000
            p=FramePacket('cam',i,i*.052,'synthetic',np.zeros((2,2,3),np.uint8),
                          FrameTiming(i,receive_perf_counter_ns=ns))
            group=[SimpleNamespace(region_id=n,packet=p,data_valid=not (bad and n=='C'),mask=1) for n in names]
            if mixed:group[-1].packet=SimpleNamespace()
            with patch('controllers.dual_vision_display.time.perf_counter_ns',return_value=ns+42_000_000):
                DualVisionDisplayMixin._accept_same_frame_group(app,group,det)
        for i in range(6):feed(i)
        self.assertTrue(app._window_ready)
        feed(7);self.assertFalse(app._window_ready)
        feed(8,bad=True);self.assertFalse(any(r['fresh'] for r in rows[-3:]))
        feed(9,mixed=True);self.assertIsNone(app._vision_latest_result)
