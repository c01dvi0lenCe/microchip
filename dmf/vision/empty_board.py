"""Session-local empty-board reference; called only on the layout observer worker."""
import cv2
import numpy as np

from .live_array_sites import PITCH


def pose(transform):
    c = np.float32([[[3, 3], [23, 3], [23, 23], [3, 23]]]) * PITCH
    return cv2.perspectiveTransform(c, np.linalg.inv(transform))[0]


class BackgroundMismatch(ValueError):
    pass


def check_pose(anchor, current):
    pitch = np.linalg.norm(anchor[1] - anchor[0]) / 20
    if np.linalg.norm(current - anchor, axis=1).max() > .15 * pitch:
        raise BackgroundMismatch('芯片位置已变化，请在未加样时重新记录空背景')


class EmptySeries:
    def __init__(self, domain, start):
        self.domain, self.start = domain, start
        self.frames = []
        self.previous = self.anchor = None

    def add(self, domain, sdk, stamp, rect, transform):
        if stamp <= self.start:
            return None
        if domain != self.domain or stamp-self.start > 3_000_000_000:
            raise ValueError('空背景采集超时或预览会话已改变')
        if self.previous:
            n, t = self.previous
            if sdk == n and stamp == t:
                return None
            if sdk <= n or not 0 < stamp-t <= 400_000_000:
                raise ValueError('空背景采集帧序或时间不连续，请重采')
        corners = pose(transform)
        if self.anchor is None:
            self.anchor = corners
        else:
            check_pose(self.anchor, corners)
            # Reject a local moving occluder as well as scene-wide changes.
            diff = cv2.absdiff(rect[::2,::2], self.frames[0][::2,::2]).max(axis=2)
            if cv2.boxFilter((diff > 20).astype('float32'),-1,(12,12)).max() > .45:
                raise ValueError('采集期间有移动、遮挡或照明变化，请重采')
        self.frames.append(rect)
        self.previous = sdk, stamp
        if len(self.frames) == 8:
            return np.median(np.stack(self.frames), axis=0).astype('uint8')
        return None
