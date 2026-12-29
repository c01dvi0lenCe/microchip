"""Opt-in, bit-exact native 512 single-tile G4 preprocessing.

The original predictor, model package and thresholds remain untouched. Only a
single native uint8 BGR tile skips the no-op letterbox/restore and tensor stack;
every other input uses the original implementation. No speed claim is implied.
"""
from contextlib import nullcontext
import time

import numpy as np
import cv2

from .g4_model import G4UNetPredictor


_MEAN = np.array([.485, .456, .406], dtype=np.float32)
_STD = np.array([.229, .224, .225], dtype=np.float32)
_RGB_TABLE = np.ascontiguousarray(
    ((np.arange(256, dtype=np.float32)[:, None] / np.float32(255.) - _MEAN) / _STD).T)
_RGB_TABLE.flags.writeable = False


def native_tensor(image, torch_module=None):
    """Return contiguous float32 CHW, exactly matching frozen image_tensor.

The 256-entry tables use /255, subtraction and division in that order in
float32; the lookups change neither the rounding nor the RGB channel order.
Only newly allocated storage is modified; input views and source frames stay
unchanged. Torch is imported on demand if the caller does not supply it.
"""
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8
            or image.shape != (512, 512, 3)):
        raise ValueError('native_tensor requires a 512x512 uint8 BGR image')
    if torch_module is None:
        import torch as torch_module
    chw = np.empty((3, 512, 512), dtype=np.float32)
    for i, plane in enumerate(reversed(cv2.split(image))):
        cv2.LUT(plane, _RGB_TABLE[i], dst=chw[i])
    return torch_module.from_numpy(chw)


class NativeTileG4Predictor(G4UNetPredictor):
    """Independent single-tile implementation; not enabled in the legacy GUI."""

    runtime_implementation = 'g4_native_single_v1'
    profile_tiles = False

    def __init__(self, folder, device='auto', batch_size=1):
        if type(batch_size) is not int or batch_size != 1:
            raise ValueError('native G4 requires batch_size=1')
        super().__init__(folder, device=device, batch_size=1)

    def _infer(self, images):
        if not (isinstance(images, (list, tuple)) and len(images) == 1
                and isinstance(images[0], np.ndarray)
                and images[0].dtype == np.uint8 and images[0].shape == (512, 512, 3)):
            return super()._infer(images)
        torch = self.torch
        profile = getattr(self,"profile_tiles",False)
        if profile:
            start=time.perf_counter_ns()
            gpu=self.device=="cuda"
            marks=[]
            def mark():
                if gpu:
                    e=torch.cuda.Event(enable_timing=True);e.record();marks.append(e)
                else:marks.append(time.perf_counter_ns())
        x = native_tensor(images[0], torch).unsqueeze(0)
        if profile:
            prepared=time.perf_counter_ns();mark()
        x=x.to(self.device)
        if profile:mark()
        context = torch.autocast('cuda', dtype=torch.float16) if self.device == 'cuda' else nullcontext()
        with torch.inference_mode(), context:
            output = self.model(x)
        if profile:mark()
        if not torch.isfinite(output).all():
            raise ValueError('nonfinite U-Net logits')
        binary=(output.float().sigmoid() >= .5).to(torch.uint8)
        if profile:mark()
        host=binary.cpu()
        if profile:mark()
        masks = host.numpy()[:, 0] * 255
        if profile:
            if gpu:marks[-1].synchronize()
            spans=[a.elapsed_time(b) if gpu else (b-a)/1e6 for a,b in zip(marks,marks[1:])]
            self.tile_timing=dict(preprocess_ms=(prepared-start)/1e6,
                **dict(zip(("h2d_ms","forward_ms","threshold_ms","d2h_ms"),spans)),
                tile_wall_ms=(time.perf_counter_ns()-start)/1e6,
                allocated_bytes=torch.cuda.memory_allocated() if gpu else None,
                clock="cuda_events_and_host" if gpu else "host")
        return [masks[0]]
