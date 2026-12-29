import tempfile
import threading
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import Mock, patch
import numpy as np

from dmf.experiment.actuator import AMActuator, SerialTransport
from dmf.experiment.sources import LiveSource
from dmf.experiment.segmenter import UNetSegmenter
from dmf.experiment.policy import Decision
from dmf.vision.contracts import FramePacket


class AdapterTests(unittest.TestCase):
    def test_lost_session_during_visual_hold_or_completion_is_a_terminal_error(self):
        transport = Mock(error="ERR:BP_FAULT")
        a = AMActuator("experiment", {"enable_am_output": True}, lambda _: transport)
        for decision in (Decision("Hold"), Decision("Complete"), Decision("Update", 7)):
            result = a.execute(decision)
            self.assertFalse(result.accepted)
            self.assertEqual(result.error, "ERR:BP_FAULT")
            self.assertFalse(result.sent)
        transport.apply.assert_not_called()
        shut = a.close()
        self.assertTrue(shut.accepted)
        self.assertEqual(a.transport_error, "ERR:BP_FAULT")

    def test_offline_and_dry_run_never_construct_transport(self):
        for mode in ('offline','dry_run'):
            factory=Mock(side_effect=AssertionError('hardware must not be opened'))
            a=AMActuator(mode,{},transport_factory=factory)
            first=a.execute(Decision('Start',2))
            self.assertFalse(first.sent);self.assertTrue(first.accepted)
            self.assertFalse(a.execute(Decision('Hold')).sent)
            self.assertFalse(a.execute(Decision('Retry',2)).sent)
            a.close();factory.assert_not_called()

    def test_hold_is_suppressed_retry_reasserts_target_and_failed_ack_not_accepted(self):
        transport=Mock();transport.apply.return_value=(123,True,'')
        a=AMActuator('experiment',{'enable_am_output':True},transport_factory=lambda _:transport)
        self.assertTrue(a.execute(Decision('Start',2)).accepted)
        a.execute(Decision('Hold'));self.assertEqual(transport.apply.call_count,1)
        a.execute(Decision('Retry',2));self.assertEqual(transport.apply.call_count,2)
        self.assertEqual(transport.apply.call_args.args[0],{2:1})
        transport.apply.return_value=(125,False,'ACK timeout')
        self.assertFalse(a.execute(Decision('Update',3)).accepted)
        self.assertEqual(a.active,2)
        a.close()

    def test_hardware_requires_explicit_enable(self):
        factory=Mock()
        with self.assertRaises(ValueError):AMActuator('experiment',{},transport_factory=factory)
        factory.assert_not_called()

    def test_blocking_camera_is_bounded_by_frame_timeout(self):
        class Slow:
            def read(self,timeout_s):time.sleep(.2);return np.zeros((8,8,3),np.uint8)
            def close(self):pass
        started=time.monotonic()
        source=LiveSource({'frame_timeout_s':.03},factory=lambda:Slow())
        with self.assertRaises(TimeoutError):next(iter(source))
        source.close();self.assertLess(time.monotonic()-started,.15)

    def test_slow_camera_initialization_uses_separate_startup_timeout(self):
        class Camera:
            def read(self,timeout_s):return np.zeros((8,8,3),np.uint8)
            def close(self):pass
        def factory():
            time.sleep(.08)
            return Camera()
        source=LiveSource({'frame_timeout_s':.03,'startup_timeout_s':.3},factory=factory)
        try:
            packet=next(iter(source))
            self.assertEqual(packet.image_bgr.shape,(8,8,3))
        finally:
            source.close()

    def test_camera_commands_run_off_caller_thread(self):
        class Camera:
            def __init__(self):
                self.read_started = threading.Event()
                self.command_thread = None
            def read(self,timeout_s):
                self.read_started.set()
                time.sleep(.01)
                return np.zeros((8,8,3),np.uint8)
            def mark(self,value):
                self.command_thread=threading.current_thread().name
                return value
            def close(self):pass
        camera=Camera()
        source=LiveSource({'frame_timeout_s':.03,'startup_timeout_s':.3},factory=lambda:camera)
        try:
            self.assertTrue(camera.read_started.wait(.2))
            result=source.submit_camera_command('mark','ok')
            self.assertEqual(result.result(timeout=.3),'ok')
            self.assertNotEqual(camera.command_thread,threading.current_thread().name)
        finally:
            source.close()

    def test_live_source_recovers_from_transient_camera_frame_timeout(self):
        class Camera:
            def __init__(self):self.calls=0
            def read(self,timeout_s):
                self.calls+=1
                if self.calls==1:raise TimeoutError('temporary SDK timeout')
                return np.zeros((8,8,3),np.uint8)
            def close(self):pass
        camera=Camera()
        source=LiveSource({'frame_timeout_s':.02,'startup_timeout_s':.2},factory=lambda:camera)
        try:
            packet=next(iter(source))
            self.assertEqual(packet.image_bgr.shape,(8,8,3))
            self.assertGreaterEqual(camera.calls,2)
        finally:
            source.close()

    def test_live_source_reports_sustained_frame_stall(self):
        class Camera:
            def read(self,timeout_s):
                time.sleep(.01)
                raise TimeoutError('no frame')
            def close(self):pass
        source=LiveSource({'frame_timeout_s':.01,'startup_timeout_s':.2,
                           'capture_stall_timeout_s':.05},factory=Camera)
        try:
            with self.assertRaisesRegex(TimeoutError,'produced no frame'):
                next(iter(source))
        finally:
            source.close()

    @unittest.skipUnless(find_spec('torch'), 'PyTorch is optional; install torch to test TorchScript backend')
    def test_torchscript_binary_mask_has_original_shape(self):
        import torch
        class Binary(torch.nn.Module):
            def forward(self,x):return x[:,:1]*20-10
        with tempfile.TemporaryDirectory() as td:
            model=Path(td)/'test.pt'
            torch.jit.trace(Binary(),torch.zeros(1,3,16,16)).save(str(model))
            segmenter=UNetSegmenter({'model_path':str(model),'backend':'torchscript',
                'input_size':[16,16],'mean':[0,0,0],'std':[1,1,1],'output':'logits','threshold':.5})
            frame=np.zeros((24,32,3),np.uint8);frame[4:18,6:22]=255
            result=segmenter.process(FramePacket('test',0,0,'test',frame))
            self.assertEqual(result.mask.shape,(24,32))
            self.assertEqual(set(np.unique(result.mask)),{0,255})
            self.assertTrue(result.detected)

    def test_serial_total_deadline_bounds_ack_wait(self):
        from tests.test_p1_link import Port as P1Port

        class Port(P1Port):
            def __init__(self, *args, **kwargs):
                super().__init__()
                self.write_timeout = kwargs['write_timeout']
                self.confirm_begin = False
        cfg={'serial':{'port':'FAKE','baudrate':115200,'ack_timeout_s':.25,'command_timeout_s':.03,'max_retries':0}}
        with patch('serial.Serial',Port):
            transport=SerialTransport(cfg)
            start=time.monotonic();_,applied,_=transport.apply({2:1});elapsed=time.monotonic()-start
            transport.close()
        self.assertFalse(applied);self.assertLess(elapsed,.10)

    def test_serial_total_deadline_also_bounds_blocked_write(self):
        from tests.test_p1_link import Port as P1Port

        class Port(P1Port):
            def __init__(self, *args, **kwargs):
                super().__init__()
                self.write_timeout = kwargs['write_timeout']

            def write(self, data):
                if data.startswith(b"BEGIN:"):
                    time.sleep(self.write_timeout)
                    raise TimeoutError('blocked write')
                return super().write(data)
        cfg={'serial':{'port':'FAKE','baudrate':115200,'ack_timeout_s':.25,'command_timeout_s':.03,'max_retries':0}}
        with patch('serial.Serial',Port):
            transport=SerialTransport(cfg)
            start=time.monotonic();_,applied,_=transport.apply({2:1});elapsed=time.monotonic()-start
            transport.close()
        self.assertFalse(applied);self.assertLess(elapsed,.10)


if __name__=='__main__':unittest.main()
