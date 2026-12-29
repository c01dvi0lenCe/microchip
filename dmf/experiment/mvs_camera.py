"""Hikrobot MVS USB3 camera adapter for the live-source contract."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import sys
import time
import ctypes
from threading import Lock

import cv2
import numpy as np
from dmf.recording import RecordingJournal, sidecar_paths, clock_stamp
from .mvs_recording import RawFrame, RecordingPump


_sdk_lock = Lock()
_sdk_initialized = False
# MV_E_NODATA and MV_E_GC_TIMEOUT in Hikrobot's MvErrorDefine header.
_SDK_WAIT_RESULTS = {0x80000007, 0x80000107, 0x8000020c}


def _load_sdk(parameters):
    sdk_path = parameters.get("sdk_python_path") or os.environ.get("MVS_SDK_PYTHON")
    if not sdk_path:
        runtime = os.environ.get("MVCAM_COMMON_RUNENV")
        if runtime:
            sdk_path = str(Path(runtime) / "Samples" / "Python" / "MvImport")
    if not sdk_path or not Path(sdk_path).is_dir():
        raise RuntimeError(
            "MVS Python SDK bindings not found; set source.parameters.sdk_python_path "
            "or MVS_SDK_PYTHON to the MvImport directory"
        )

    sdk_path = str(Path(sdk_path).resolve())
    if sdk_path not in sys.path:
        sys.path.insert(0, sdk_path)
    try:
        camera_module = importlib.import_module("MvCameraControl_class")
        params = importlib.import_module("CameraParams_const")
        headers = importlib.import_module("CameraParams_header")
        pixels = importlib.import_module("PixelType_header")
    except (ImportError, OSError) as exc:
        raise RuntimeError(f"Could not load Hikrobot MVS SDK: {exc}") from exc
    return camera_module.MvCamera, params, headers, pixels


def _serial_bytes(device_info):
    if device_info.nTLayerType == 0x00000004:
        return bytes(device_info.SpecialInfo.stUsb3VInfo.chSerialNumber).split(b"\0", 1)[0]
    if device_info.nTLayerType in (0x00000001, 0x00000040):
        return bytes(device_info.SpecialInfo.stGigEInfo.chSerialNumber).split(b"\0", 1)[0]
    return b""


def convert_mvs_buffer(width, height, pixel_type, buffer, pixels):
    """Convert supported 8-bit MVS frames to owned BGR uint8 arrays."""
    image = np.frombuffer(buffer, dtype=np.uint8)
    expected = int(width) * int(height)
    if expected <= 0:
        raise ValueError('MVS image dimensions must be positive')
    rgb = getattr(pixels, 'PixelType_Gvsp_RGB8_Packed', None)
    bgr = getattr(pixels, 'PixelType_Gvsp_BGR8_Packed', None)
    if pixel_type in (rgb, bgr) and pixel_type is not None:
        if image.size != expected * 3:
            raise ValueError(f'Expected {expected * 3} image bytes, received {image.size}')
        image = image.reshape((int(height), int(width), 3))
        return cv2.cvtColor(image, cv2.COLOR_RGB2BGR) if pixel_type == rgb else image.copy()
    if image.size != expected:
        raise ValueError(f"Expected {expected} image bytes, received {image.size}")
    image = image.reshape((int(height), int(width)))
    # PFNC sensor order differs from OpenCV's historical two-letter aliases.
    conversions = {
        pixels.PixelType_Gvsp_BayerRG8: cv2.COLOR_BayerRGGB2BGR,
        pixels.PixelType_Gvsp_BayerGR8: cv2.COLOR_BayerGRBG2BGR,
        pixels.PixelType_Gvsp_BayerGB8: cv2.COLOR_BayerGBRG2BGR,
        pixels.PixelType_Gvsp_BayerBG8: cv2.COLOR_BayerBGGR2BGR,
    }
    if pixel_type == pixels.PixelType_Gvsp_Mono8:
        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    if pixel_type not in conversions:
        raise ValueError(
            f"Unsupported MVS pixel format 0x{int(pixel_type):08x}; "
            "configure Mono8, Bayer8, RGB8 Packed or BGR8 Packed (uncompressed)"
        )
    return cv2.cvtColor(image, conversions[pixel_type])


class _MjpegAvi:
    """Compress full colour frames independently; only the ordered writer touches AVI."""
    quality = 90

    def __init__(self, path, size, rate, pixels):
        self.path, self.size, self.rate, self.pixels = path, size, rate, pixels
        self.writer = None

    def open(self):
        if not all(hasattr(cv2, name) for name in
                   ('VIDEOWRITER_PROP_RAW_VIDEO', 'VIDEOWRITER_PROP_KEY_INTERVAL')):
            raise RuntimeError(f'OpenCV {cv2.__version__} does not support packet-based MJPEG recording. '
                               'Use start_vision_gui.cmd in the project vision environment.')
        self.writer = cv2.VideoWriter(str(self.path), cv2.CAP_FFMPEG,
            cv2.VideoWriter_fourcc(*'MJPG'), self.rate, self.size,
            [cv2.VIDEOWRITER_PROP_RAW_VIDEO, 1, cv2.VIDEOWRITER_PROP_KEY_INTERVAL, 1])
        if not self.writer.isOpened():
            self.writer.release()
            raise OSError('Cannot open MJPEG AVI with OpenCV/FFmpeg; check vision environment and output disk')

    def compress(self, frame):
        info = frame.metadata
        if (info['width'], info['height']) != self.size:
            raise ValueError('Recording frame size changed')
        bgr = frame.bgr(convert_mvs_buffer, self.pixels)
        ok, packet = cv2.imencode('.jpg', bgr, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
        if not ok:
            raise OSError('JPEG frame compression failed')
        return packet

    def write(self, packet):
        self.writer.write(packet.reshape(1, -1))

    def close(self):
        self.writer.release()


class MvsCamera:
    returns_owned_frames = True  # convert_mvs_buffer never exposes the SDK pool
    _capture_epoch = 0
    recording_backend = 'sdk'
    # Bounded burst reserve (~1 second at the native 20MP Bayer frame rate).
    recording_byte_limit = 384 * 1024 * 1024
    recording_frame_limit = 20

    def __init__(self, parameters):
        global _sdk_initialized
        self.recording_backend = parameters.get('recording_backend', 'sdk')
        if self.recording_backend not in ('parallel_mjpeg', 'sdk'):
            raise ValueError('recording_backend must be parallel_mjpeg or sdk')
        self.camera = None
        self.started = False
        self.closed = False
        self.handle_created = False
        self.device_open = False
        self.recording = False
        self.recording_path = None
        self.recording_journal = None
        self.last_recording_error = ''
        self.last_frame_metadata = None
        self.electrode_stream = None
        self.device_snapshot = {}
        self._acquisition_restore = {}
        self.camera_type, self.params, self.headers, self.pixels = _load_sdk(parameters)
        self._initialize_sdk()
        try:
            self._open(parameters)
        except Exception as exc:
            try:
                self.close()
            except Exception as cleanup_error:
                exc.add_note(f'Camera cleanup: {cleanup_error}')
            raise

    def _initialize_sdk(self):
        global _sdk_initialized
        with _sdk_lock:
            if not _sdk_initialized:
                code = self.camera_type.MV_CC_Initialize()
                if code != 0:
                    raise RuntimeError(f"MVS SDK initialization failed (0x{code:08x})")
                _sdk_initialized = True

    def _check(self, code, operation):
        if code != 0:
            if (int(code) & 0xffffffff) == 0x80000003:
                raise RuntimeError(f"MVS {operation} failed (0x80000003): invalid SDK call order")
            raise RuntimeError(f"MVS {operation} failed (0x{int(code) & 0xffffffff:08x}); "
                               "check USB3 connection/driver or close the owning MVS device")

    def _open(self, parameters):
        devices = self.headers.MV_CC_DEVICE_INFO_LIST()
        transport = self.params.MV_USB_DEVICE | self.params.MV_GIGE_DEVICE
        self._check(self.camera_type.MV_CC_EnumDevices(transport, devices), "device enumeration")
        serial = str(parameters.get("serial_number", "")).strip()
        if not serial and devices.nDeviceNum > 1:
            raise RuntimeError('Multiple MVS cameras found; configure serial_number explicitly')
        selected = None
        available = []
        for index in range(devices.nDeviceNum):
            info = ctypes.cast(
                devices.pDeviceInfo[index], ctypes.POINTER(self.headers.MV_CC_DEVICE_INFO)
            ).contents
            found = _serial_bytes(info).decode("ascii", errors="replace")
            available.append(found or f"device[{index}] without a readable serial number")
            if (serial and found == serial) or (not serial and selected is None):
                selected = info
        if selected is None:
            raise RuntimeError(f"MVS camera {serial!r} not found; available devices: {available}")

        self.camera = self.camera_type()
        self._check(self.camera.MV_CC_CreateHandle(selected), "create handle")
        self.handle_created = True
        self._check(self.camera.MV_CC_OpenDevice(self.params.MV_ACCESS_Exclusive, 0), "open device")
        self.device_open = True
        nodes=getattr(self.camera,'MV_CC_SetImageNodeNum',None)
        if nodes is not None:
            self._check(nodes(8), 'configure eight acquisition buffers')
        self._configure_acquisition(parameters)
        self.device_snapshot = {'serial_number': _serial_bytes(selected).decode('ascii', errors='replace')}
        if parameters.get('acquisition_fps') is not None:
            self.device_snapshot.update(requested_fps=parameters['acquisition_fps'],
                                        AcquisitionFrameRate=self._get_float('AcquisitionFrameRate'),
                                        AcquisitionFrameRateEnable=self._get_bool('AcquisitionFrameRateEnable'))
        for name, reader in (('Width', self._get_int), ('Height', self._get_int),
                             ('PixelFormat', self._get_enum), ('TriggerMode', self._get_enum),
                             ('AcquisitionMode', self._get_enum), ('ExposureTime', self._get_float),
                             ('ExposureAuto', self._get_enum), ('GainAuto', self._get_enum),
                             ('Gain', self._get_float), ('ResultingFrameRate', self._get_float)):
            try:
                self.device_snapshot[name] = reader(name)
            except RuntimeError:
                self.device_snapshot[name] = None
        self._set_preview_strategy()
        self._start_grabbing()

    def _configure_acquisition(self, parameters):
        self._acquisition_restore = {}
        continuous = parameters.get('continuous_acquisition', False)
        if type(continuous) is not bool:
            raise ValueError('continuous_acquisition must be a boolean')
        if not continuous:
            if parameters.get('acquisition_fps') is not None:
                raise ValueError('requested FPS requires continuous_acquisition')
            return
        # Explicit preview mode only; do not change exposure, gain or user sets.
        for name, desired in (('AcquisitionMode', 2), ('TriggerMode', 0)):
            original = self._get_enum(name)
            if original != desired:
                self._check(self.camera.MV_CC_SetEnumValue(name, desired), f'set {name}')
                self._acquisition_restore[name] = original

        size=parameters.get('required_size')
        if size is not None and tuple(size)!=(self._get_int('Width'),self._get_int('Height')):
            raise ValueError(f'相机不是要求的全分辨率 {size}，请在 MVS 恢复全幅 ROI')
        fps=parameters.get('acquisition_fps')
        if fps is None:return
        if type(fps) not in (int,float) or not np.isfinite(fps) or fps<=0:
            raise ValueError('acquisition_fps must be a finite positive number')
        enabled=self._get_bool('AcquisitionFrameRateEnable')
        if not enabled:
            self._check(self.camera.MV_CC_SetBoolValue('AcquisitionFrameRateEnable',True),'enable camera FPS')
            self._acquisition_restore['AcquisitionFrameRateEnable']=enabled
        old=self._get_float('AcquisitionFrameRate')
        if old!=fps:
            self._check(self.camera.MV_CC_SetFloatValue('AcquisitionFrameRate',fps),'set camera FPS')
            self._acquisition_restore['AcquisitionFrameRate']=old
        if (not self._get_bool('AcquisitionFrameRateEnable') or
                not np.isclose(self._get_float('AcquisitionFrameRate'),fps,rtol=.01) or
                not np.isclose(self._get_float('ResultingFrameRate'),fps,rtol=.05)):
            raise RuntimeError(f'相机未确认 {fps} fps；检查曝光、ROI 和帧率设置')

    def _get_bool(self,name):
        value=ctypes.c_bool()
        self._check(self.camera.MV_CC_GetBoolValue(name,value),f'read {name}')
        return value.value

    def _restore_acquisition(self):
        errors = []
        for name, original in reversed(list(getattr(self, '_acquisition_restore', {}).items())):
            try:
                if name=='AcquisitionFrameRateEnable':ret=self.camera.MV_CC_SetBoolValue(name,original)
                elif name=='AcquisitionFrameRate':ret=self.camera.MV_CC_SetFloatValue(name,original)
                else:ret=self.camera.MV_CC_SetEnumValue(name,original)
                self._check(ret, f'restore {name}')
            except RuntimeError as exc:
                errors.append(str(exc))
        self._acquisition_restore = {}
        if errors:
            raise RuntimeError('; '.join(errors))

    def read(self, timeout_s):
        if self.closed or not self.started:
            raise RuntimeError("MVS camera is closed")
        if self.recording:
            frame = self._pump.preview(timeout_s)
        else:
            if getattr(self, '_preview_error', ''):
                raise RuntimeError(self._preview_error)
            frame = self._grab_raw(timeout_s)
        info = frame.metadata
        image = frame.bgr(convert_mvs_buffer, self.pixels)
        # read() owns this public value: SDK capture can be several frames ahead.
        self.last_frame_metadata = dict(info)
        return image

    def _clear_sdk_backlog(self):
        self._check(self.camera.MV_CC_ClearImageBuffer(), "clear stale SDK image buffers")

    def _stop_grabbing(self):
        if self.started:
            self._check(self.camera.MV_CC_StopGrabbing(), "stop acquisition")
            self.started = False

    def _start_grabbing(self):
        self._check(self.camera.MV_CC_StartGrabbing(), "start acquisition")
        # MVS can restart SDK numbering at zero after every successful StartGrabbing.
        self._capture_epoch = time.perf_counter_ns()
        self.started = True

    def _resume_preview(self):
        self._stop_grabbing()
        self._set_preview_strategy()
        self._start_grabbing()

    def _set_preview_strategy(self):
        try:
            self._check(self.camera.MV_CC_SetGrabStrategy(self.headers.MV_GrabStrategy_LatestImagesOnly),
                        "set latest preview strategy")
        except Exception as exc:
            self._preview_error = str(exc)
            raise
        self._preview_error = ''

    def _grab_raw(self, timeout_s, journal=None):
        frame = self.headers.MV_FRAME_OUT()
        code = self.camera.MV_CC_GetImageBuffer(frame, max(1, int(float(timeout_s) * 1000)))
        unsigned_code = int(code) & 0xffffffff
        if unsigned_code in _SDK_WAIT_RESULTS:
            raise TimeoutError(f"MVS did not deliver a frame before timeout (0x{unsigned_code:08x})")
        self._check(unsigned_code, "acquire image buffer")
        metadata = None
        loss = 'raw_copy_failed'
        try:
            try:
                received = clock_stamp()
                info = frame.stFrameInfo
                ticks = ((int(info.nDevTimeStampHigh) << 32) | int(info.nDevTimeStampLow)
                         if hasattr(info, 'nDevTimeStampHigh') else '')
                metadata = dict(
                    capture_epoch=self._capture_epoch,
                    sdk_frame_number=getattr(info, 'nFrameNum', ''), device_timestamp_raw=ticks,
                    sdk_host_timestamp_raw=getattr(info, 'nHostTimeStamp', ''),
                    host_receive_monotonic_ns=received['host_monotonic_ns'],
                    host_receive_perf_counter_ns=received['host_perf_counter_ns'],
                    host_utc_ns=received['host_utc_ns'], timestamp_source='host_receive_perf_counter',
                    width=info.nWidth, height=info.nHeight, pixel_type=int(info.enPixelType),
                    sensor_offset_x=getattr(info,'nOffsetX',None),sensor_offset_y=getattr(info,'nOffsetY',None))
                if not frame.pBufAddr or info.nFrameLen <= 0:
                    raise ValueError("MVS returned an empty SDK image buffer")
                raw = ctypes.string_at(frame.pBufAddr, info.nFrameLen)
                result = RawFrame(raw, metadata, getattr(info, 'nExtendWidth', 0) or info.nWidth,
                                  getattr(info, 'nExtendHeight', 0) or info.nHeight)
                loss = 'sdk_buffer_release_failed'
            finally:
                # No journal I/O, encoder or BGR conversion with an SDK buffer.
                self._check(self.camera.MV_CC_FreeImageBuffer(frame), "release image buffer")
        except Exception:
            if metadata is not None and journal is not None:
                journal.observe_capture(metadata)
                journal.record_loss(metadata, loss)
            raise
        if journal is not None:
            journal.observe_capture(metadata)
        return result

    def start_recording(self, path):
        if self.recording:
            raise RuntimeError("camera recording is already active")
        output = Path(path).expanduser().resolve()
        if output.suffix.lower() != ".avi":
            raise ValueError("MVS recording output must use the .avi extension")
        output.parent.mkdir(parents=True, exist_ok=True)
        def occupied(candidate):
            return candidate.exists() or any(path.exists() for path in sidecar_paths(candidate).values())
        if occupied(output):
            base = output
            index = 1
            while occupied(output):
                output = base.with_name(f"{base.stem}_{index:03d}{base.suffix}")
                index += 1

        width = self._get_int("Width")
        height = self._get_int("Height")
        pixel_type = self._get_enum("PixelFormat")
        frame_rate = self._get_float("ResultingFrameRate")
        mjpeg = (_MjpegAvi(output, (width, height), frame_rate, self.pixels)
                 if self.recording_backend == 'parallel_mjpeg' else None)
        settings = dict(getattr(self, 'device_snapshot', {}), recording_backend=self.recording_backend)
        settings.update(raw_queue_bytes=self.recording_byte_limit,raw_queue_frames=self.recording_frame_limit)
        if mjpeg:
            settings.update(jpeg_quality=mjpeg.quality, jpeg_workers=4)
        journal = RecordingJournal(output, frame_rate, getattr(self, 'electrode_stream', None),
                                   camera_settings=settings)
        pump = RecordingPump(self._grab_raw, mjpeg.write if mjpeg else self._input_record_frame,
                             journal, self.recording_byte_limit, self.recording_frame_limit,
                             prepare=mjpeg.compress if mjpeg else None)
        encoder_started = preview_suspended = False
        try:
            # MVS rejects strategy changes while the device is grabbing.
            self._stop_grabbing()
            preview_suspended = True
            self._check(self.camera.MV_CC_SetGrabStrategy(self.headers.MV_GrabStrategy_OneByOne),
                        "set sequential recording strategy")
            self._start_grabbing()
            if mjpeg:
                mjpeg.open()
            else:
                self._start_sdk_encoder(output, width, height, pixel_type, frame_rate)
            self._close_encoder = mjpeg.close if mjpeg else self._stop_sdk_encoder
            encoder_started = True
            # Linearization point: frames buffered before the recorder was ready
            # are not attributed to it. No parallel Get or unreleased SDK pointer.
            self._clear_sdk_backlog()
            pump.start()
        except Exception as exc:
            error = str(exc)
            pump.finish()
            if encoder_started:
                try:
                    self._close_encoder()
                except Exception as stop_error:
                    error += f'; {stop_error}'
            if preview_suspended:
                try:
                    self._resume_preview()
                except Exception as restore_error:
                    error += f'; {restore_error}'
            journal.close(error)
            raise
        self._pump = pump
        self.recording_journal = journal
        self.last_recording_error = ''
        self.recording = True
        self.recording_path = output
        return str(output)

    def _start_sdk_encoder(self, output, width, height, pixel_type, frame_rate):
        record = self.headers.MV_CC_RECORD_PARAM()
        record.enPixelType = self.headers.MvGvspPixelType(pixel_type)
        record.nWidth, record.nHeight = width, height
        record.fFrameRate, record.nBitRate = frame_rate, 8000
        record.enRecordFmtType = self.headers.MV_FormatType_AVI
        record.strFilePath = str(output).encode("utf-8")
        self._check(self.camera.MV_CC_StartRecord(record), "start recording")

    def _stop_sdk_encoder(self):
        self._check(self.camera.MV_CC_StopRecord(), "stop recording")

    def _get_int(self, name):
        value = self.headers.MVCC_INTVALUE()
        self._check(self.camera.MV_CC_GetIntValue(name, value), f"read {name}")
        return int(value.nCurValue)

    def _get_enum(self, name):
        value = self.headers.MVCC_ENUMVALUE()
        self._check(self.camera.MV_CC_GetEnumValue(name, value), f"read {name}")
        return int(value.nCurValue)

    def _get_float(self, name):
        value = self.headers.MVCC_FLOATVALUE()
        self._check(self.camera.MV_CC_GetFloatValue(name, value), f"read {name}")
        rate = float(value.fCurValue)
        if not np.isfinite(rate) or (rate <= 0 if name == 'ResultingFrameRate' else rate < 0):
            raise RuntimeError(f"MVS returned invalid {name}: {rate}")
        return rate

    def _input_record_frame(self, frame):
        frame_info = self.headers.MV_CC_INPUT_FRAME_INFO_EX()
        frame_info.enPixelType = frame.metadata['pixel_type']
        frame_info.nWidth = frame.encode_width
        frame_info.nHeight = frame.encode_height
        # ctypes casts the owned bytes without another full-frame allocation;
        # frame remains alive until this synchronous SDK input call returns.
        frame_info.pData = ctypes.cast(frame.pixels, ctypes.POINTER(ctypes.c_ubyte))
        frame_info.nDataLen = len(frame.pixels)
        self._check(self.camera.MV_CC_InputOneFrameEx(frame_info), "write recording frame")

    def stop_recording(self):
        if not self.recording:
            return None
        path = self.recording_path
        error = self._pump.finish()
        try:
            self._close_encoder()
        except Exception as exc:
            error = '; '.join(filter(None, (error, str(exc))))
        finally:
            self.recording = False
            self.recording_path = None
            self._pump = None
            try:
                self.recording_journal.close(error)
            except Exception as exc:
                self.last_recording_error = str(exc)
                raise
            finally:
                self.recording_journal = None
                if not getattr(self, 'closed', False):
                    # Never reconfigure a strategy while a Get or encoder write
                    # is active. A restore failure is a preview fault, not AVI damage.
                    try:
                        self._resume_preview()
                    except Exception:
                        if not self.last_recording_error:
                            raise
        return str(path)

    def close(self):
        global _sdk_initialized
        if self.closed:
            return
        self.closed = True
        close_errors = []
        try:
            if self.camera is not None:
                if self.recording:
                    try:
                        self.stop_recording()
                    except Exception:
                        pass
                if self.started:
                    code = self.camera.MV_CC_StopGrabbing()
                    if code:
                        close_errors.append(f'MVS stop acquisition failed (0x{int(code) & 0xffffffff:08x})')
                    self.started = False
                if self.device_open:
                    try:
                        self._restore_acquisition()
                    except RuntimeError as exc:
                        close_errors.append(str(exc))
                    self.camera.MV_CC_CloseDevice()
                    self.device_open = False
                if self.handle_created:
                    self.camera.MV_CC_DestroyHandle()
                    self.handle_created = False
        finally:
            with _sdk_lock:
                if _sdk_initialized:
                    self.camera_type.MV_CC_Finalize()
                    _sdk_initialized = False
        if close_errors:
            raise RuntimeError('; '.join(close_errors))


def open_camera(parameters):
    return MvsCamera(parameters)
