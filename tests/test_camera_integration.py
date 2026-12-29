import ctypes
from pathlib import Path
from types import SimpleNamespace
import tempfile
import json
import time
import unittest
from unittest.mock import patch

import numpy as np
import yaml

from dmf.experiment.mvs_camera import MvsCamera, convert_mvs_buffer
from tests.test_mvs_camera import PixelTypes


class CameraConfigurationTests(unittest.TestCase):
    def test_partial_local_settings_preserve_shared_source(self):
        from dmf.experiment.camera_config import load_camera_config
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'camera_mvs.yaml'
            base.write_text(yaml.safe_dump({'camera_model': 'MV-CS200-10UC', 'source': {
                'backend': 'plugin', 'frame_timeout_s': .5,
                'parameters': {'continuous_acquisition': True, 'sdk_python_path': ''}}}))
            base.with_name('camera_mvs.local.yaml').write_text(
                yaml.safe_dump({'source': {'parameters': {'serial_number': 'test'}}}))
            config = load_camera_config(base)
            self.assertEqual(config['source']['backend'], 'plugin')
            self.assertTrue(config['source']['parameters']['continuous_acquisition'])
            self.assertEqual(config['source']['parameters']['serial_number'], 'test')

    def test_invalid_local_config_is_not_silently_ignored(self):
        from dmf.experiment.camera_config import load_camera_config
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'camera_mvs.yaml'
            base.write_text('source: {backend: plugin}')
            base.with_name('camera_mvs.local.yaml').write_text('source: null')
            with self.assertRaisesRegex(ValueError, 'source'):
                load_camera_config(base)


class MvsIntegrationTests(unittest.TestCase):
    def camera_with_code(self, code):
        camera = MvsCamera.__new__(MvsCamera)
        camera.closed = False
        camera.started = True
        camera.recording = False
        camera.headers = SimpleNamespace(MV_FRAME_OUT=SimpleNamespace)
        camera.camera = SimpleNamespace(MV_CC_GetImageBuffer=lambda *args: code)
        return camera

    def test_usb_disconnect_is_fatal_not_retryable_timeout(self):
        with self.assertRaisesRegex(RuntimeError, '80000302'):
            self.camera_with_code(ctypes.c_int32(0x80000302).value).read(.1)

    def test_no_data_remains_retryable(self):
        with self.assertRaises(TimeoutError):
            self.camera_with_code(0x80000007).read(.1)

    def test_rgb_and_bgr_packed_formats_return_owned_bgr(self):
        pixels = SimpleNamespace(**{key: getattr(PixelTypes, key)
                                    for key in vars(PixelTypes) if key.startswith('PixelType_')},
                                 PixelType_Gvsp_RGB8_Packed=10, PixelType_Gvsp_BGR8_Packed=11)
        rgb = np.full((4, 4, 3), [220, 110, 20], np.uint8)
        actual = convert_mvs_buffer(4, 4, 10, rgb.tobytes(), pixels)
        np.testing.assert_array_equal(actual, rgb[:, :, ::-1])
        bgr = convert_mvs_buffer(4, 4, 11, actual.tobytes(), pixels)
        np.testing.assert_array_equal(bgr, actual)
        self.assertTrue(bgr.flags.owndata)

    def test_multiple_unbound_cameras_require_explicit_serial(self):
        camera = MvsCamera.__new__(MvsCamera)
        camera.params = SimpleNamespace(MV_USB_DEVICE=4, MV_GIGE_DEVICE=1)
        camera.headers = SimpleNamespace(MV_CC_DEVICE_INFO_LIST=lambda: SimpleNamespace(nDeviceNum=2))
        camera.camera_type = SimpleNamespace(MV_CC_EnumDevices=lambda *args: 0)
        with self.assertRaisesRegex(RuntimeError, 'serial_number'):
            camera._open({})

    def test_continuous_mode_is_set_before_grabbing_and_restored(self):
        camera = MvsCamera.__new__(MvsCamera)
        calls = []
        camera._get_enum = lambda name: {'AcquisitionMode': 2, 'TriggerMode': 1}[name]
        camera.camera = SimpleNamespace(MV_CC_SetEnumValue=lambda name, value: calls.append((name, value)) or 0)
        camera._configure_acquisition({'continuous_acquisition': True})
        self.assertEqual(calls, [('TriggerMode', 0)])
        camera._restore_acquisition()
        self.assertEqual(calls[-1], ('TriggerMode', 1))


class CameraAcceptanceTests(unittest.TestCase):
    def test_recording_manifest_preserves_actual_camera_settings(self):
        from dmf.recording import RecordingJournal
        with tempfile.TemporaryDirectory() as folder:
            journal = RecordingJournal(Path(folder) / 'no-video.avi', 19.25,
                                       camera_settings={'ExposureTime': 5000., 'Gain': 0.})
            with self.assertRaises(OSError):
                journal.close()
            manifest = json.loads(journal.paths['manifest'].read_text())
            self.assertEqual(manifest['camera_settings']['ExposureTime'], 5000.)
            self.assertEqual(manifest['status'], 'incomplete')

    def test_camera_only_check_writes_photo_and_frame_timing_without_model(self):
        from scripts.check_live_camera import check_camera
        from dmf.experiment.sources import LiveSource

        class Camera:
            device_snapshot = {'Width': 24, 'Height': 16}
            def read(self, timeout_s):
                time.sleep(.005)
                return np.full((16, 24, 3), 150, np.uint8)
            def close(self):
                pass

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'camera_mvs.yaml'
            base.write_text('source: {backend: plugin, frame_timeout_s: 0.2}')
            output = Path(folder) / 'capture'
            report = check_camera(base, output, .04,
                                  source_factory=lambda config: LiveSource(config, factory=Camera))
            self.assertEqual(report['status'], 'capture_complete', report)
            self.assertGreater(report['frames'], 1)
            self.assertTrue(report['camera_released'])
            self.assertFalse(report['serial_opened'])
            self.assertFalse(report['control_output'])
            self.assertTrue((output / 'last_frame.png').exists())
            self.assertIn('receive_perf_counter_ns', (output / 'frames.csv').read_text())
            self.assertEqual(json.loads((output / 'report.json').read_text())['status'], 'capture_complete')
            with self.assertRaises(FileExistsError):
                check_camera(base, output, .04)

    def test_camera_failure_is_reported_and_worker_is_released(self):
        from scripts.check_live_camera import check_camera
        from dmf.experiment.sources import LiveSource

        def fail():
            raise RuntimeError('injected USB error')

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'camera_mvs.yaml'
            base.write_text('source: {backend: plugin, frame_timeout_s: 0.2}')
            report = check_camera(base, Path(folder) / 'capture', .04,
                                  source_factory=lambda config: LiveSource(config, factory=fail))
            self.assertEqual(report['status'], 'error')
            self.assertIn('injected USB error', report['errors'][0])
            self.assertTrue(report['camera_released'])


if __name__ == '__main__':
    unittest.main()
