from pathlib import Path
import tempfile
import time
import threading
import tkinter as tk
import unittest
from unittest.mock import patch
import numpy as np
from app_controller import STM32MatrixController
from dmf.vision.contracts import FramePacket


class Predictor:
    device='software_fixture'; batch_size=4
    def predict_batch(self,images):return [np.where(im[:,:,0]<50,255,0).astype(np.uint8) for im in images]


class RealtimeControllerTests(unittest.TestCase):
    def setUp(self):
        self.root=tk.Tk();self.root.withdraw();self.app=STM32MatrixController(self.root,operator_only=True)
        self.temp=tempfile.TemporaryDirectory()

    def tearDown(self):
        if hasattr(self.app,'stop_realtime_detection'):
            self.app.stop_realtime_detection()
            d=self.app._vision_detector
            if d:d.worker.join(3)
        self.app.camera_running=False;self.app.on_close();self.temp.cleanup()

    def feature(self):self.assertTrue(hasattr(self.app,'start_realtime_detection'),'Realtime sensing UI missing')

    def test_daily_default_records_without_detection(self):
        self.assertTrue(hasattr(self.app,'recording_vision_var'))
        self.assertFalse(self.app.recording_vision_var.get())
        self.assertFalse(hasattr(self.app,'vision_mode_combo'))

    def test_preview_only_until_explicit_readonly_button(self):
        import queue
        from types import SimpleNamespace
        a=self.app;button=a.btn_readonly_detection
        self.assertEqual(button.cget('text'),'开启检测')
        button.invoke()
        self.assertIn('请先开启预览',a.vision_status_var.get())
        raw=np.zeros((64,64,3),np.uint8)
        packet=FramePacket('fixture',1,.125,'host_receive_monotonic',raw)
        a._hardware_camera_queue=queue.Queue()
        a._hardware_camera_queue.put(packet)
        a._hardware_first_frame=True;a.camera_running=True
        a._hardware_camera_source=SimpleNamespace(device_snapshot={})
        a.vision_package_var.set(self.temp.name)
        with patch('dmf.vision.auto_detector.AutoMoveDetector') as factory, patch.object(
                a,'_show_camera_bgr'),patch.object(a,'_poll_realtime_vision'),patch.object(
                a,'_submit_camera_recording_command') as recording,patch.object(
                a.electrode_transactions,'apply_changes') as send:
            a._poll_hardware_camera()
            factory.assert_not_called()
            a.btn_readonly_detection.invoke()
            factory.assert_called_once()
            detector=factory.return_value
            detector.submit.assert_called_once_with(packet)
            self.assertEqual(button.cget('text'),'停止检测')
            self.assertTrue(a._vision_accepting)
            a._recording_vision={'data':{'status':'recording'}}
            button.invoke();detector.stop.assert_not_called()
            a._recording_vision=None
            button.invoke();detector.stop.assert_called_once()
            self.assertFalse(a._vision_accepting)
            self.assertEqual(button.cget('state'),'disabled')
            self.assertEqual(a.vision_view_var.get(),'原图')
            send.assert_not_called();recording.assert_not_called()
        a._vision_detector=None;a._hardware_camera_source=None

    def test_move_preview_two_recordings_share_tracks_not_masks_or_epoch_evidence(self):
        import csv,json
        from dmf.vision.contracts import FrameTiming
        a=self.app;root=self.root;out=Path(self.temp.name);a._vision_output_root=out
        a.vision_package_var.set(str(out));a.camera_running=True
        raw=np.full((840,1280,3),230,np.uint8)
        raw[275:325,275:325]=0;raw[375:425,675:725]=0
        raw.flags.writeable=False
        def packet(epoch,sdk,video=None):
            ns=time.perf_counter_ns()
            return FramePacket('live',sdk,time.monotonic(),'host_receive_monotonic',raw,
                FrameTiming(sdk,time.monotonic_ns(),ns,clock_domain='host_monotonic',capture_epoch=epoch,
                            recording_path=str(video) if video else None))
        def wait(predicate):
            deadline=time.monotonic()+4
            while not predicate():
                root.update();time.sleep(.003)
                self.assertLess(time.monotonic(),deadline,a.vision_status_var.get())
        a._latest_camera_packet=packet(10,0);a.latest_camera_frame_bgr=raw
        a._start_pair_pick(move_only=True)
        with patch.object(a,'_camera_native_point',side_effect=[(312,304),(710,409),(400,300),(480,300)]):
            for _ in range(4):a._vision_roi_press(None)
        self.assertFalse(a._mix_pair)
        with patch('dmf.vision.native_inference.NativeTileG4Predictor',return_value=Predictor()), \
             patch.object(a,'_submit_camera_recording_command') as camera, \
             patch.object(a.electrode_transactions,'apply_changes') as electrodes:
            a._toggle_continuous_detection();d=a._vision_detector;tracks=a._outlet_tracks
            def feed(epoch,sdk,video=None):
                a._refresh_dual_regions()
                p=packet(epoch,sdk,video);a._latest_camera_packet=p;a._submit_realtime_packet(p)
                wait(lambda:all(t.last and t.last[0][1]==epoch and t.last[1]==sdk for t in tracks.values()))
                return p
            for i in range(1,4):feed(10,i)
            self.assertTrue(all(t.state=='following' for t in tracks.values()))
            for epoch in (11,13):
                v=out/f'segment{epoch}.avi';v.touch()
                self.assertTrue(a._begin_linked_recording(v));camera.assert_called_with('start_recording',v)
                a.camera_recording=True;a._recording_vision_started(v)
                packets=[feed(epoch,0,v)]
                self.assertTrue(all(t.state=='reconfirm' and not t.accepted for t in tracks.values()))
                self.assertFalse(a._window_ready)
                packets.append(feed(epoch,1,v))
                self.assertTrue(all(t.state=='following' for t in tracks.values()))
                with v.with_suffix('.timestamps.csv').open('w',newline='') as f:
                    w=csv.writer(f);w.writerow(('capture_epoch','sdk_frame_number','host_receive_perf_counter_ns'))
                    for p in packets:w.writerow((*p.capture_key,p.timing.receive_perf_counter_ns))
                v.with_suffix('.recording.json').write_text(json.dumps(dict(continuity=dict(
                    sdk_missing_between_received=0,local_dropped_frames=0))))
                a._request_camera_recording_stop();camera.assert_called_with('stop_recording')
                a.camera_recording=False;a._recording_vision_finished(v);wait(lambda:a._recording_vision is None)
                data=json.loads(v.with_suffix('.vision-session.json').read_text(encoding='utf8'))
                self.assertEqual(data['errors'],[])
                self.assertEqual(data['summary']['timely_complete_group_frames'],2)
                with (Path(data['detection_directory'])/'regions.csv').open() as f:
                    rows=list(csv.DictReader(f))
                self.assertEqual(len(rows),4)
                self.assertEqual({r['capture_epoch'] for r in rows},{str(epoch)})
                self.assertTrue(all((Path(data['detection_directory'])/r['mask_path']).is_file() for r in rows))
                self.assertIs(a._vision_detector,d);self.assertIs(a._outlet_tracks,tracks)
                self.assertTrue(a._vision_accepting);feed(epoch+1,0);feed(epoch+1,1)
            self.assertEqual(d.scan_completed,0);electrodes.assert_not_called()

    def test_move_cold_lookup_scans_only_one_still_and_does_not_arm_tracking(self):
        from controllers.move_discovery import find_once
        a=self.app
        image=np.full((800,1000,3),230,np.uint8)
        image[275:325,275:325]=0;image[375:425,675:725]=0;image.flags.writeable=False
        a._latest_camera_packet=FramePacket('live',45,.1,'fixture',image)
        a.camera_running=True;a._vision_roi=(180,200,600,300);a._vision_output_root=Path(self.temp.name)
        with patch('controllers.move_discovery.NativeTileG4Predictor',return_value=Predictor()), \
             patch('controllers.move_discovery._choose') as choose, \
             patch.object(a.electrode_transactions,'apply_changes') as tx:
            find_once(a);worker=a._finder
            deadline=time.monotonic()+4
            while not choose.called and time.monotonic()<deadline:self.root.update();time.sleep(.003)
            choose.assert_called_once()
            result=choose.call_args.args[1]
            self.assertEqual((result.packet.capture_identity,len(result.components)),(45,2))
            self.assertEqual((worker.submitted,worker.completed),(1,1))
            self.assertFalse(a._outlet_tracks);self.assertIsNone(a._vision_detector);tx.assert_not_called()

    def test_outlet_two_clicks_no_drag_no_scan_no_control(self):
        from dmf.vision.task_regions import TaskBinding
        a=self.app
        raw=np.full((840,1280,3),240,np.uint8)
        a._latest_camera_packet=FramePacket('fixture',7,.3,'fixture',raw)
        a.latest_camera_frame_bgr=raw;a.camera_running=True
        a._vision_output_root=Path(self.temp.name)
        a.vision_package_var.set(self.temp.name)
        a._start_outlet_selection(414)
        self.assertIn('261',a.vision_status_var.get())
        with patch.object(a,'_camera_native_point',side_effect=[(300,410),(400,410)]):
            for _ in range(2):
                a._vision_roi_press(None);a._vision_roi_release(None)
        self.assertEqual(a.vision_mode_var.get(),'储液池跟随')
        self.assertFalse(a._vision_selecting)
        self.assertEqual([r.region_id for r in a._current_observation_regions()],['outlet414'])
        with patch('dmf.vision.native_inference.NativeTileG4Predictor',return_value=Predictor()):
            self.assertTrue(a.start_realtime_detection())
            d=a._vision_detector
            self.assertTrue(d.same_frame_groups);self.assertFalse(d.inspection_enabled)
            a.stop_realtime_detection();d.worker.join(3);a._poll_realtime_vision()
            self.assertEqual(d.scan_completed,0)
        binding=TaskBinding({261:((280,390),(320,430)),262:((380,390),(420,430))},
                            (1280,840),'fixture','digest')
        a._vision_binding=binding;a._start_outlet_selection(414)
        self.assertFalse(a._vision_selecting)
        self.assertEqual(a._outlet_seeds['outlet414'].first,(300,410))
        self.assertTrue(np.all(raw==240))

    def test_outlet_late_region_or_prior_capture_cannot_move_current_watch(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from dmf.vision.contracts import FrameTiming
        a=self.app
        raw=np.zeros((800,900,3),np.uint8)
        def packet(i,epoch):
            return FramePacket('live',i,i*.052,'host_receive_monotonic',raw,
                FrameTiming(i,receive_perf_counter_ns=time.perf_counter_ns(),capture_epoch=epoch))
        a._latest_camera_packet=packet(100,0)
        a._install_outlet(414,(220,380),(300,380));a._arm_outlet_tracks()
        region,=a._vision_last_regions=a._current_observation_regions()
        track=a._outlet_tracks[region.region_id]
        body=dict(centroid_px=(280,380),bbox_xywh=(250,350,60,60),area_px=3000)
        def accept(p,region_epoch):
            group=(SimpleNamespace(region_id=region.region_id,roi=region.roi,epoch=region_epoch,
                   packet=p,data_valid=True,mask=raw[:,:,0],components=(body,)),)
            a._accept_same_frame_group(group,Mock())
        a._watch_run=None
        p=a._latest_camera_packet
        accept(p,region.epoch)
        self.assertEqual(track.state,'candidate')
        a._latest_camera_packet=packet(0,1)
        accept(p,region.epoch)
        self.assertIsNone(a._vision_latest_result)
        accept(a._latest_camera_packet,region.epoch+1)
        self.assertIsNone(a._vision_latest_result)
        accept(a._latest_camera_packet,region.epoch)
        self.assertIsNone(track.center)
        a._latest_camera_packet=packet(1,1);accept(a._latest_camera_packet,region.epoch)
        self.assertEqual(track.state,'following')

    def test_planned_mix_is_opt_in_and_rearms_at_two_original_outlets(self):
        a=self.app
        raw=np.zeros((950,1400,3),np.uint8)
        a._latest_camera_packet=FramePacket('fixture',0,.05,'fixture',raw)
        a.latest_camera_frame_bgr=raw
        a._install_outlet(414,(300,220),(400,220))
        a._install_outlet(416,(300,680),(400,680))
        self.assertEqual(a._mix_pair,())
        a._toggle_outlet_mix()
        self.assertFalse(a._mix_pair)
        with patch.object(a,'_camera_native_point',return_value=(600,400)):
            a._vision_roi_press(None)
        self.assertEqual(a._mix_pair,('outlet414','outlet416'))
        session={'data':{}}
        try:
            a._recording_vision=session;a._arm_outlet_tracks()
            a._toggle_outlet_mix()
            self.assertEqual(len(a._current_observation_regions()),2)
            self.assertEqual(session['data']['planned_mix_regions']['joint'],'mix414_416')
            self.assertEqual(len(a._mix_pair),2)
        finally:a._recording_vision=None
        a._toggle_outlet_mix()
        self.assertEqual(a._mix_pair,())

    def test_can_nominate_two_in_place_without_reservoir_provenance(self):
        a=self.app
        raw=np.zeros((950,1400,3),np.uint8)
        a._latest_camera_packet=FramePacket('fixture',0,.05,'fixture',raw)
        a.latest_camera_frame_bgr=raw
        a._start_pair_pick()
        with patch.object(a,'_camera_native_point',side_effect=[(320,220),(600,510),(465,400),(565,400)]):
            for _ in range(4):a._vision_roi_press(None);a._vision_roi_release(None)
        self.assertFalse(a._vision_selecting)
        self.assertEqual(a._mix_pair,('dropA','dropB'));self.assertEqual(a._mix_target,(465,400))
        self.assertEqual({r.region_id for r in a._current_observation_regions()},{'dropA','dropB'})
        s={'data':{}}
        try:a._recording_vision=s;a._arm_outlet_tracks()
        finally:a._recording_vision=None
        self.assertEqual(s['data']['planned_mix_regions']['joint'],'mix_dropA_dropB')
        self.assertTrue(all('reservoir' not in v for v in s['data']['picked_pixel_seeds']))
        self.assertNotIn('outlet_pixel_seeds',s['data'])

    def test_single_task_requires_chip_then_one_contained_region(self):
        from dmf.vision.task_regions import TaskRegion
        a=self.app
        a.vision_mode_var.set('单任务')
        frame=np.full((350,400,3),123,np.uint8)
        a._latest_camera_packet=FramePacket('camera',1,0,'fixture',frame)
        a.latest_camera_frame_bgr=frame
        a._select_vision_watch()
        self.assertTrue(a._vision_selecting)
        a._locate_vision_chip()
        a._vision_select_start=(40,30)
        with patch.object(a,'_camera_native_point',return_value=(239,229)):
            a._vision_roi_release(None)
        self.assertEqual(a._vision_roi,(40,30,200,200))
        a._select_vision_watch()
        a._vision_select_start=(38,30)
        with patch.object(a,'_camera_native_point',return_value=(100,120)):
            a._vision_roi_release(None)
        self.assertEqual(a._vision_pixel_regions,[])
        with self.assertRaisesRegex(ValueError,'选择一个'):a._current_observation_regions()
        a._vision_pixel_regions=[TaskRegion('edge',(239,229,2,1))]
        with self.assertRaisesRegex(ValueError,'芯片范围内'):a._current_observation_regions()
        a._vision_pixel_regions=[TaskRegion('edge',(239,229,1,1))]
        self.assertEqual(len(a._current_observation_regions()),1)
        a._latest_camera_packet=FramePacket('different',1,0,'fixture',frame)
        with self.assertRaisesRegex(ValueError,'采集域'):a._current_observation_regions()

    def test_chip_preview_outlines_do_not_modify_raw_image(self):
        a=self.app
        a._vision_roi=(10,10,40,30)
        frame=np.zeros((60,100,3),np.uint8)
        with patch.object(a,'_camera_preview_target_size',return_value=(100,60)),patch.object(a,'_show_camera_frame') as show:
            a._show_camera_bgr(frame)
        self.assertTrue(show.call_args.args[0][10,10].any())
        self.assertFalse(frame.any())

    def test_redraw_replaces_domain_and_missing_region_blocks_record(self):
        a=self.app;a.camera_running=True
        image=np.zeros((180,200,3),np.uint8)
        a.latest_camera_frame_bgr=image;a._latest_camera_packet=FramePacket('cam',0,0,'fixture',image)
        a.recording_vision_var.set(True)
        with patch.object(a,'_submit_camera_recording_command') as cmd,patch.object(a,'start_realtime_detection') as model:
            a.toggle_camera_recording();cmd.assert_not_called();model.assert_not_called()
        for x in (10,40):
            a._select_vision_watch();a._vision_select_start=(x,10)
            with patch.object(a,'_camera_native_point',return_value=(x+20,40)):
                a._vision_roi_release(None)
            self.assertEqual([r.roi for r in a._current_observation_regions()],[(x,10,21,31)])
        a.recording_vision_var.set(False);a.vision_package_var.set('absent')
        with patch.object(a,'_submit_camera_recording_command') as cmd,patch.object(a,'start_realtime_detection') as model:
            a.toggle_camera_recording();self.assertEqual(cmd.call_args.args[0],'start_recording');model.assert_not_called()

    def test_expired_overlay_uses_latest_raw_even_with_no_new_result(self):
        from types import SimpleNamespace
        from dmf.vision.contracts import FrameTiming
        a=self.app;raw=np.zeros((30,30,3),np.uint8);old=raw.copy()
        stale=FramePacket('live',1,1,'fixture',old,FrameTiming(1,receive_perf_counter_ns=time.perf_counter_ns()-300_000_000))
        a._vision_latest_result=SimpleNamespace(region_id='watch1',mask=old[:,:,0],packet=stale,data_valid=True)
        a._latest_camera_packet=FramePacket('live',2,2,'fixture',raw)
        a.latest_camera_frame_bgr=raw;a._vision_accepting=True;a.vision_view_var.set('叠加')
        with patch.object(a,'_show_camera_bgr') as show:
            a._vision_view_changed();self.assertIs(show.call_args.args[0],raw);self.assertFalse(show.call_args.kwargs)

    def test_detector_submission_failure_does_not_stop_raw_capture(self):
        import queue
        from unittest.mock import Mock
        a=self.app;a._hardware_camera_queue=queue.Queue(maxsize=1)
        d=Mock();d.submit.side_effect=RuntimeError('inference input failed')
        a._vision_detector=d;a._vision_accepting=True;a.camera_recording=True
        p=FramePacket('live',1,1,'fixture',np.zeros((20,20,3),np.uint8))
        try:
            a._put_latest_camera_packet(p)
            self.assertIs(a._hardware_camera_queue.get_nowait(),p)
            self.assertEqual(a._vision_submit_failure,(d,'inference input failed'))
            self.assertTrue(a.camera_recording);self.assertFalse(a._vision_accepting)
        finally:a._vision_detector=None;a.camera_recording=False

    def test_record_button_starts_and_stops_sensing_without_electrode_actions(self):
        from concurrent.futures import Future
        from types import SimpleNamespace
        self.app.camera_running=True
        image=np.full((384,384,3),200,np.uint8)
        from dmf.vision.contracts import FrameTiming
        from dmf.vision.task_regions import TaskRegion
        self.app._latest_camera_packet=FramePacket('fixture',0,0.,'fixture',image,FrameTiming(
            0,time.monotonic_ns(),time.perf_counter_ns(),clock_domain='host_monotonic'))
        self.app._vision_pixel_regions=[TaskRegion('watch1',(20,20,128,128))]
        self.app.recording_vision_var.set(True)
        self.app.latest_camera_frame_bgr=image
        self.app.vision_package_var.set(self.temp.name)
        self.app._vision_output_root=Path(self.temp.name)/'sessions'
        video=Path(self.temp.name)/'capture.avi';commands=[]
        def command(method,*args):
            commands.append(method);future=Future();future.set_result(str(video));return future
        self.app._hardware_camera_source=SimpleNamespace(submit_camera_command=command)
        try:
            with patch('dmf.vision.native_inference.NativeTileG4Predictor',return_value=Predictor()), \
                 patch.object(self.app,'_camera_recording_output_path',return_value=video), \
                 patch.object(self.app.electrode_transactions,'apply_changes') as electrodes:
                self.app.toggle_camera_recording()
                until=time.monotonic()+4
                while not self.app.camera_recording and time.monotonic()<until:
                    self.root.update();time.sleep(.01)
                self.assertTrue(self.app.camera_recording)
                self.app.toggle_camera_recording()
                until=time.monotonic()+4
                while self.app._recording_vision is not None and time.monotonic()<until:
                    self.root.update();time.sleep(.01)
                self.assertIsNone(self.app._recording_vision)
                self.assertEqual(commands,['start_recording','stop_recording'])
                electrodes.assert_not_called()
                self.assertTrue(video.with_suffix('.vision-session.json').exists())
                self.assertTrue(self.app.camera_running)
        finally:self.app._hardware_camera_source=None

    def start(self):
        self.feature();self.app.camera_running=True
        if hasattr(self.app,'vision_mode_var'):self.app.vision_mode_var.set('完整同帧')
        im=np.full((640,800,3),200,np.uint8);im[200:260,300:380]=0
        self.app._latest_camera_packet=FramePacket('fixture',0,0,'fixture',im)
        self.app.latest_camera_frame_bgr=im
        self.app.vision_package_var.set(self.temp.name)
        self.app._vision_output_root=Path(self.temp.name)/'sessions'
        with patch('controllers.realtime_vision_controller.G4UNetPredictor',return_value=Predictor()):
            self.assertTrue(self.app.start_realtime_detection())
            until=time.monotonic()+3
            while self.app._vision_latest_result is None and time.monotonic()<until:
                self.app._poll_realtime_vision();time.sleep(.01)
        self.assertIsNotNone(self.app._vision_latest_result)

    def test_no_automatic_camera_model_or_serial_connection(self):
        self.feature();self.assertIsNone(self.app._vision_detector)
        self.assertEqual(self.app._vision_settings['batch_size'],1,
            'Known G4 batch mismatch must remain batch1 after GUI restart')
        with patch.object(self.app,'start_camera') as camera,patch.object(self.app.electrode_transactions,'apply_changes') as tx:
            self.assertFalse(self.app.start_realtime_detection());camera.assert_not_called();tx.assert_not_called()
        self.assertEqual(str(self.app.visual_start_button['state']),'disabled')

    def test_real_result_does_not_update_control_detection_fields(self):
        self.start()
        self.assertIsNone(self.app.detected_cell)
        self.assertEqual(self.app.detected_cells,[])
        self.assertEqual(self.app._active_electrode_ids(),set())
        self.assertEqual(str(self.app.visual_start_button['state']),'disabled')

    def test_camera_failure_clears_photo_source_and_disables_capture_buttons(self):
        self.app._hardware_camera_stop = threading.Event()
        self.app._hardware_camera_source = None
        self.app.latest_camera_frame_bgr = np.ones((8, 8, 3), np.uint8)
        self.app._latest_camera_packet = object()
        self.app._hardware_camera_failed(RuntimeError('injected disconnect'))
        self.assertIsNone(self.app.latest_camera_frame_bgr)
        self.assertIsNone(self.app._latest_camera_packet)
        self.assertFalse(self.app.camera_running)
        self.assertEqual(str(self.app.btn_camera_photo['state']), 'disabled')
        self.assertEqual(str(self.app.btn_camera_record['state']), 'disabled')

    def test_capture_buttons_wait_for_first_real_frame(self):
        import queue
        from types import SimpleNamespace
        image = np.full((8, 8, 3), 180, np.uint8)
        self.app._hardware_camera_queue = queue.Queue()
        self.app._hardware_camera_queue.put(FramePacket('fixture', 1, 0, 'fixture', image))
        self.app._hardware_first_frame = True
        self.app._hardware_camera_source = SimpleNamespace(device_snapshot={})
        self.app.camera_running = False
        self.app.btn_camera_photo.config(state='disabled')
        self.app.btn_camera_record.config(state='disabled')
        with patch.object(self.app, '_show_camera_bgr'):
            self.app._poll_hardware_camera()
        self.assertEqual(str(self.app.btn_camera_photo['state']), 'normal')
        self.assertEqual(str(self.app.btn_camera_record['state']), 'normal')
        self.app._hardware_camera_source = None

    def test_overlay_uses_result_frame_not_latest_raw(self):
        self.start();r=self.app._vision_latest_result
        self.app._latest_camera_packet=FramePacket('fixture',9,1,'fixture',np.full((640,800,3),255,np.uint8))
        self.app.latest_camera_frame_bgr=self.app._latest_camera_packet.image_bgr
        self.app.vision_view_var.set('叠加')
        with patch.object(self.app,'_show_camera_frame') as show:
            self.app._vision_view_changed()
        rendered=show.call_args.args[0]
        self.assertTrue(np.array_equal(rendered[10,10],r.packet.image_bgr[10,10,::-1]))
        self.assertEqual(self.app._vision_display_frame_id,0)

    def test_stopping_sensing_does_not_stop_camera_or_open_loop(self):
        self.start()
        with patch.object(self.app,'stop_camera') as camera,patch.object(self.app,'stop_timed_mixing') as tasks:
            self.app.stop_realtime_detection();camera.assert_not_called();tasks.assert_not_called()
        self.assertTrue(self.app.camera_running)

    def test_camera_stop_stops_sensing_and_clears_old_overlay(self):
        self.start();d=self.app._vision_detector
        self.app.stop_camera();d.worker.join(3)
        self.assertTrue(d.stopping.is_set());self.assertIsNone(self.app._vision_latest_result)
        self.assertEqual(self.app.vision_view_var.get(),'原图')

    def test_close_cancels_detection_poll_after_worker_has_settled(self):
        self.start();d=self.app._vision_detector
        self.app.stop_realtime_detection();d.worker.join(3)
        self.assertFalse(self.app._stop_realtime_for_close())
        self.assertIsNone(self.app._vision_poll_id)

    def test_invalid_local_vision_config_does_not_break_raw_gui_startup(self):
        root=tk.Tk();root.withdraw()
        try:
            with patch('controllers.realtime_vision_controller.load_yaml',return_value={'model_package':None}):
                app=STM32MatrixController(root,operator_only=True)
            self.assertIn('配置',app.vision_status_var.get())
            self.assertIsNone(app._vision_detector)
            app.on_close()
        finally:
            try:root.destroy()
            except tk.TclError:pass

    def test_start_cancels_pending_roi_selection(self):
        self.app._vision_selecting=True;self.app._vision_select_start=(1,2)
        self.start()
        self.assertFalse(self.app._vision_selecting)
        self.assertIsNone(self.app._vision_select_start)

    def test_late_roi_mouse_events_cannot_change_running_detector_domain(self):
        self.start();domain=self.app._vision_detector.roi
        self.app._vision_selecting=True;self.app._vision_select_start=(1,2)
        with patch.object(self.app,'_camera_native_point',return_value=(100,120)):
            self.app._vision_roi_press(object());self.app._vision_roi_release(object())
        self.assertEqual(self.app._vision_roi,domain)

    def test_dual_mode_records_pixel_region_without_control_or_electrode_identity(self):
        self.assertTrue(hasattr(self.app,'vision_mode_var'),'Dual sensing mode missing')
        from dmf.vision.task_regions import TaskRegion
        from dmf.vision.contracts import FrameTiming
        self.app.camera_running=True;self.app.vision_mode_var.set('双层优先')
        self.app._vision_settings['native_single']=False
        self.app._vision_pixel_regions=[TaskRegion('watch',(280,180,150,120))]
        im=np.full((640,800,3),200,np.uint8);im[200:260,300:380]=0
        packet=FramePacket('fixture',0,0.,'host_monotonic',im,
            FrameTiming(capture_frame_id=0,receive_monotonic_ns=time.monotonic_ns(),clock_domain='host_monotonic'))
        self.app._latest_camera_packet=packet;self.app.latest_camera_frame_bgr=im
        self.app.vision_package_var.set(self.temp.name);self.app._vision_output_root=Path(self.temp.name)/'sessions'
        with patch('controllers.realtime_vision_controller.G4UNetPredictor',return_value=Predictor()):
            self.assertTrue(self.app.start_realtime_detection())
            until=time.monotonic()+3
            while (self.app._vision_latest_result is None or self.app._vision_latest_result.region_id!='watch') and time.monotonic()<until:
                self.app._poll_realtime_vision();time.sleep(.005)
        r=self.app._vision_latest_result
        self.assertIsNotNone(r);self.assertEqual(r.region_id,'watch');self.assertEqual(r.mask.shape,(120,150))
        self.assertIsNone(r.target_electrode);self.assertFalse(r.control_eligible)
        self.assertIsNone(self.app.detected_cell);self.assertEqual(self.app._active_electrode_ids(),set())
        overlay=self.app._vision_render_bgr(r,'叠加')
        self.assertEqual(overlay.shape,im.shape)

    def test_epoch_change_clears_cached_result_before_new_observation(self):
        self.assertTrue(hasattr(self.app,'vision_mode_var'))
        from dmf.vision.task_regions import TaskRegion
        self.app.camera_running=True;self.app.vision_mode_var.set('双层优先')
        image=np.full((640,800,3),200,np.uint8)
        self.app._latest_camera_packet=FramePacket('fixture',0,0.,'fixture',image)
        self.app.latest_camera_frame_bgr=image
        self.app._vision_settings['native_single']=False
        self.app._vision_pixel_regions=[TaskRegion('watch',(280,180,150,120),epoch=0)]
        self.app.vision_package_var.set(self.temp.name);self.app._vision_output_root=Path(self.temp.name)/'sessions'
        with patch('controllers.realtime_vision_controller.G4UNetPredictor',return_value=Predictor()):
            self.assertTrue(self.app.start_realtime_detection())
            until=time.monotonic()+3
            while (self.app._vision_latest_result is None or self.app._vision_latest_result.region_id!='watch') and time.monotonic()<until:
                self.app._poll_realtime_vision();time.sleep(.005)
        old=self.app._vision_latest_result
        self.assertIsNotNone(old)
        self.app._vision_pixel_regions=[TaskRegion('watch',(280,180,150,120),epoch=1)]
        self.app._refresh_dual_regions()
        self.assertNotIn('watch',self.app._vision_region_results)
        self.assertIsNone(self.app._vision_latest_result,'old epoch result must not remain displayed')

    def test_daily_page_exposes_no_scheduler_or_result_selector(self):
        self.assertTrue(hasattr(self.app,'vision_mode_var'))
        self.start()
        self.assertFalse(hasattr(self.app,'vision_mode_combo'))
        self.app.stop_realtime_detection()
        self.assertFalse(hasattr(self.app,'vision_region_combo'))

    def test_invalid_scheduling_config_fails_closed_with_specific_error(self):
        self.feature()
        self.assertIn('inspection_period_s',self.app._vision_settings)
        self.assertIn('max_inspection_age_s',self.app._vision_settings)
        with patch('controllers.realtime_vision_controller.load_yaml',return_value={'task_period_s':0}):
            from controllers.realtime_vision_controller import RealtimeVisionControllerMixin
            app=object.__new__(RealtimeVisionControllerMixin)
            app._init_realtime_vision()
            self.assertIn('task_period_s',app._vision_config_error)


if __name__=='__main__':unittest.main()
