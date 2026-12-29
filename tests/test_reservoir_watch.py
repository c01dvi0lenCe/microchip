import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from controllers.reservoir_vision import ReservoirVisionMixin
from dmf.vision.reservoir_watch import MixWindow, OutletSeed, OutletWatch, PickedSeed, outlet_cells


def body(x=410,y=400):
    return dict(area_px=4500,centroid_px=(x,y),bbox_xywh=(x-40,y-32,80,64))


class OutletTest(unittest.TestCase):
    def setUp(self):
        self.seed=OutletSeed(414,(400,400),(500,400),(0,0,1200,960))
        self.track=OutletWatch(self.seed)

    def feed(self,i,parts,**kwargs):
        self.track.observe(self.track.region,parts,source=kwargs.pop('source','usb'),
                           frame_id=i,seconds=kwargs.pop('seconds',i*.055),**kwargs)

    def test_layout_and_oriented_search(self):
        self.assertEqual(outlet_cells(414),(413,261,262))
        for eid in range(402,417,2):
            throat,first,inner=outlet_cells(eid)
            self.assertEqual(throat,eid-1)
            self.assertIn(abs(inner-first),(1,20))
        for eid in (401,413,417,420):
            with self.assertRaises(ValueError):outlet_cells(eid)
        for pt in ((401,401),(700,400),(400,399)):
            with self.assertRaises(ValueError):OutletSeed(414,(400,400),pt,self.seed.bounds).initial()
        with self.assertRaises(ValueError):OutletSeed(414,(30,30),(130,30),self.seed.bounds).initial()

    def test_connected_edge_duplicate_stale_then_track_and_lose(self):
        edge=dict(body(),bbox_xywh=(self.seed.initial().roi[0],330,160,100))
        self.feed(0,[edge]);self.assertEqual(self.track.state,'waiting')
        self.feed(1,[body()]);self.feed(1,[body()]);self.assertEqual(self.track.state,'candidate')
        self.feed(2,[body()],fresh=False);self.feed(3,[body()]);self.assertIsNone(self.track.center)
        self.feed(4,[body(420)]);self.assertEqual(self.track.state,'following')
        first=self.track.region
        self.feed(5,[body(425)]);self.assertEqual(self.track.region,first)
        self.feed(6,[body(460)]);self.assertNotEqual(self.track.region,first)
        self.feed(7,[]);self.feed(8,[body(462)])
        self.assertEqual(self.track.state,'lost')

    def test_no_borrowing_other_drops_or_backwards_time(self):
        self.feed(1,[body(),body(530)]);self.assertEqual(self.track.state,'multiple')
        self.feed(2,[body()]);self.feed(3,[body()],seconds=.02)
        self.assertIsNone(self.track.center)
        self.feed(4,[body()]);self.feed(5,[body()]);self.assertEqual(self.track.state,'following')
        self.feed(6,[body(),body(460)]);self.feed(7,[body(460)])
        self.assertEqual(self.track.state,'ambiguous')
        self.feed(1,[body()],source='new')
        self.assertEqual(self.track.region,self.seed.initial());self.assertIsNone(self.track.center)

    def test_move_rechecks_previous_location_and_never_bridges_a_capture_restart(self):
        self.track=OutletWatch(self.seed,continuous_move=True)
        old=('cam',10,'host');new=('cam',20,'host')
        for i,pt in enumerate((410,410,460,500)):
            self.feed(i,[body(pt)],source=old)
        region=self.track.region
        self.feed(0,[body(503)],source=new,seconds=.35)
        self.assertEqual((self.track.state,self.track.region,self.track.accepted),('reconfirm',region,()))
        self.feed(2,[body(505)],source=new,seconds=.46)
        self.assertFalse(self.track.accepted)
        self.feed(3,[body(506)],source=new,seconds=.51)
        self.assertEqual(self.track.state,'following')
        self.feed(8,[body(507)],source=new,seconds=.766)
        self.assertEqual(self.track.state,'reconfirm')
        self.feed(9,[body(507),body(560)],source=new,seconds=.82)
        self.assertEqual((self.track.state,self.track.accepted),('ambiguous',()))
        self.feed(10,[body(508)],source=new,seconds=.87)
        self.assertFalse(self.track.accepted)

    def test_two_outlets_do_not_merge_identity(self):
        a=self.track
        b=OutletWatch(OutletSeed(416,(400,650),(500,650),self.seed.bounds))
        app=SimpleNamespace(_outlet_tracks={t.region.region_id:t for t in (a,b)})
        det=Mock()
        for i in (0,1):
            packet=SimpleNamespace(video_id='c',capture_key=(0,i),timestamp_clock_domain='host',
                                   timestamp_s=i*.05,capture_identity=i)
            group=[SimpleNamespace(region_id=t.region.region_id,roi=t.region.roi,epoch=t.region.epoch,
                                   components=[body(430,y)],packet=packet) for t,y in ((a,433),(b,620))]
            ReservoirVisionMixin._follow_outlets(app,group,True,det)
        self.assertEqual((a.state,b.state),('conflict','conflict'))
        self.assertEqual((a.region,b.region),(a.seed.initial(),b.seed.initial()))
        self.assertIsNone(json.loads(det._event.call_args.args[-1])['observed_center'])

    def test_planned_pair_replaces_two_regions_with_one_and_counts_contours(self):
        a=self.track
        b=OutletWatch(OutletSeed(416,(400,650),(500,650),self.seed.bounds))
        tracks={t.region.region_id:t for t in (a,b)}
        app=SimpleNamespace(_outlet_tracks=tracks,_mix_pair=tuple(sorted(tracks)),_mix_window=None,_mix_target=(435,525))
        det=Mock()
        def packet(i):
            return SimpleNamespace(video_id='c',capture_key=(0,i),timestamp_clock_domain='host',
                                   timestamp_s=i*.05,capture_identity=i)
        def observation(t,parts,i):
            return SimpleNamespace(region_id=t.region.region_id,roi=t.region.roi,epoch=t.region.epoch,
                                   components=parts,packet=packet(i))
        for i in (0,1):
            ReservoirVisionMixin._follow_outlets(app,
                [observation(t,[body(430,y)],i) for t,y in ((a,433),(b,620))],True,det)
        joint=app._mix_window
        self.assertIsNone(MixWindow.near_pair([a,b],joint.source,1,.05,(1100,850)))
        self.assertEqual(app._vision_pixel_regions,[joint.region])
        self.assertEqual(joint.region.region_id,'mix414_416')
        for t in tracks.values():
            from dmf.vision.task_regions import contains_roi
            self.assertTrue(contains_roi(joint.region.roi,t.region.roi))
        for i,(parts,state) in enumerate([([body(430,433),body(430,620)],'two_contours'),
                                          ([body(430,515)],'unmatched'),
                                          ([dict(body(430,515),area_px=8950)],'one_contour'),([],'empty'),
                                          ([body()]*3,'ambiguous')],2):
            ReservoirVisionMixin._follow_outlets(app,[observation(joint,parts,i)],True,det)
            self.assertEqual(joint.state,state)
            self.assertFalse(json.loads(det._event.call_args.args[-1])['verified_mixing'])
        self.assertEqual(app._vision_pixel_regions,[joint.region])
        x,y,w,h=joint.region.roi
        joint.observe([dict(body(),bbox_xywh=(x,y,15,15))],joint.source,True)
        self.assertEqual(joint.state,'clipped')
        joint.observe([body()],joint.source,False);self.assertEqual(joint.state,'unavailable')

    def test_joint_not_created_for_distant_or_stale_pair(self):
        a=self.track;b=OutletWatch(OutletSeed(416,(400,780),(500,780),self.seed.bounds))
        for i in (1,2):
            for t,p in ((a,body(440,365)),(b,body(610,770))):
                t.observe(t.region,[p],source=('cam',),frame_id=i,seconds=i*.05)
        self.assertEqual((a.state,b.state),('following','following'))
        self.assertIsNone(MixWindow.near_pair([a,b],('cam',),2,.1,(525,565)))
        self.assertIsNone(MixWindow.near_pair([a,b],('cam',),3,.15,(525,565)))

    def test_clicked_body_keeps_a_margin_before_stretch_touches_edge(self):
        track=OutletWatch(PickedSeed('dropA',(450,350),100,(0,0,1000,900)))
        part=dict(centroid_px=(450,350),area_px=8500,bbox_xywh=(401,280,100,140))
        for i in (0,1):track.observe(track.region,[part],source='s',frame_id=i,seconds=i*.05)
        part=dict(centroid_px=(450,357),area_px=8700,bbox_xywh=(402,280,97,154))
        track.observe(track.region,[part],source='s',frame_id=2,seconds=.1)
        x,y,w,h=track.region.roi
        self.assertGreater(y+h-434,20);self.assertEqual(track.state,'following')
        other=dict(part,centroid_px=(530,350))
        track.observe(track.region,[part,other],source='s',frame_id=3,seconds=.15)
        self.assertEqual(track.state,'ambiguous')

    def test_joint_keeps_raw_sliver_out_of_task_but_not_a_real_third_drop(self):
        j=MixWindow(self.seed.initial(),100,('c',0,'h'),reference_areas=(12000,15500),
                    locations=((430,400),(530,400)))
        a=dict(body(430,400),area_px=12000);b=dict(body(530,400),area_px=15500)
        sliver=dict(centroid_px=(610,400),bbox_xywh=(600,325,22,155),area_px=1450)
        j.observe([a,b,sliver],j.source,True)
        self.assertEqual((j.state,j.accepted,j.ignored_slivers),('two_contours',(a,b),1))
        compact=dict(body(600,400),bbox_xywh=(575,375,50,50),area_px=1800)
        j.observe([a,b,compact],j.source,True)
        self.assertEqual((j.state,j.accepted),('ambiguous',()))
        j.observe([a],j.source,True)
        self.assertEqual((j.state,j.accepted),('unmatched',()))
        j.observe([dict(body(480,400),area_px=27300)],j.source,True)
        self.assertEqual(j.state,'one_contour')
        j.observe([a,b],j.source,False);self.assertEqual(j.accepted,())

    def test_joint_contracts_only_after_complete_observations_and_keeps_padding(self):
        from dmf.vision.task_regions import TaskRegion,contains_roi
        j=MixWindow(TaskRegion('pair',(100,100,670,695)),110,('c',0,'h'),
                    reference_areas=(4500,4500),locations=((400,400),(450,400)),
                    target=(420,400),bounds=self.seed.bounds)
        a,b=body(400,400),body(450,400)
        initial=j.region
        j.observe([a,b],j.source,True);j.observe([a,b],j.source,True)
        self.assertEqual(initial,j.region)
        j.observe([a,b],j.source,False)
        for _ in range(2):j.observe([a,b],j.source,True)
        self.assertEqual(initial,j.region)
        j.observe([a,b],j.source,True)
        self.assertEqual(j.region.roi[2:],(384,384))
        self.assertTrue(all(contains_roi(j.region.roi,o['bbox_xywh']) for o in (a,b)))
        self.assertEqual(j.region.epoch,initial.epoch+1)
