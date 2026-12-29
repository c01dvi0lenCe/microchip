"""Read-only E1 measurements on the projected Gerber polygons, not a switch rule."""
from dataclasses import dataclass

import cv2
import numpy as np

from .contact_geometry import component_pixels, validate_routes
from .task_regions import TaskBinding


@dataclass(frozen=True)
class ContactPixels:
    droplet: str
    route: tuple
    capture_key: tuple
    registration: str
    uncertainty_px: int
    on_b: int
    c_outer: int
    c_nominal: int
    c_inner: int
    c_largest_inner_patch: int
    occupied: frozenset[int]
    possible_occupancy: frozenset[int]
    c_front_patch: int = 0


class RegisteredFootprint:
    """Build once from TaskBinding.load for this acquisition. No estimated-grid fallback."""
    def __init__(self, binding: TaskBinding, *, capture_epoch: int, uncertainty_px: int):
        if type(uncertainty_px) is not int or not 0 < uncertainty_px < min(binding.image_size):
            raise ValueError("explicit positive development uncertainty in source pixels required")
        if not binding.manifest_sha256 or set(binding.polygons_px) != set(range(1, 421)):
            raise ValueError("complete bound Gerber map required")
        self.binding = binding
        self.epoch = capture_epoch
        self.radius = uncertainty_px
        self.kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2*self.radius+1,)*2)
        self.shapes = []
        for eid, polygon in binding.polygons_px.items():
            points = np.asarray(polygon, dtype=float)
            self.shapes.append((eid, points, points.min(axis=0), points.max(axis=0)))
        self.low = np.array([item[2] for item in self.shapes])
        self.high = np.array([item[3] for item in self.shapes])

    def measure(self, observation, *, droplet, route, tracking_state):
        if route:
            validate_routes([route])
        p = observation.packet
        if (p.video_id != self.binding.acquisition_id or p.capture_key[0] != self.epoch or
                p.image_bgr.shape != (*self.binding.image_size[::-1], 3)):
            raise ValueError("calibration outside its bound acquisition, shape or epoch")
        if observation.region_id != droplet or tracking_state != "following":
            return None
        component = component_pixels(observation)
        if component is None:
            return None
        origin, body = component
        # Rasterize at original sensor scale; preserve the polygon's teeth and
        # concavities. Padding keeps morphology away from the crop boundary.
        pad = self.radius+2
        h, w = body.shape
        offset = origin-pad
        end = origin+(w,h)+pad
        if np.any(offset < 0) or np.any(end > self.binding.image_size):
            return None
        crop = np.s_[pad:pad+h, pad:pad+w]
        on_b = outer_c = nominal_c = inner_c = largest = front = 0
        occupied, possible = set(), set()
        b,c = route[1:] if route else (None,None)
        for index in np.flatnonzero(np.all((self.low<=end) & (self.high>=offset),axis=1)):
            eid,points,_,_ = self.shapes[index]
            mask = np.zeros((h+2*pad,w+2*pad), dtype=np.uint8)
            local = np.rint((points-offset)*256).astype(np.int32)
            cv2.fillPoly(mask, [local], 1, shift=8)
            nominal = int(np.count_nonzero(body & mask[crop]))
            outer = int(np.count_nonzero(body & cv2.dilate(mask,self.kernel)[crop]))
            if nominal:
                occupied.add(eid)
            if outer:
                possible.add(eid)
            if eid == b:
                on_b = nominal
            if eid == c:
                outer_c, nominal_c = outer, nominal
                overlap = (body & cv2.erode(mask,self.kernel)[crop]).astype(np.uint8)
                inner_c = int(overlap.sum())
                if inner_c:
                    _, _, stats, _ = cv2.connectedComponentsWithStats(overlap)
                    largest = int(stats[1:,cv2.CC_STAT_AREA].max())
                    # Only the forward part of the named body on the B-facing
                    # side of C. The teeth themselves are still the Gerber mask.
                    center = (points.min(axis=0)+points.max(axis=0))/2
                    bp = np.asarray(self.binding.polygons_px[b])
                    direction = center-(bp.min(axis=0)+bp.max(axis=0))/2
                    yy,xx=np.nonzero(body)
                    u=(np.arange(w)+origin[0])*direction[0]
                    v=(np.arange(h)+origin[1])*direction[1]
                    proj=v[:,None]+u
                    body_center=(origin+np.array([xx.mean(),yy.mean()])) @ direction
                    facing=overlap & (proj>=body_center) & (proj<=center @ direction)
                    if facing.any():
                        _,_,s,_=cv2.connectedComponentsWithStats(facing.astype(np.uint8))
                        front=int(s[1:,cv2.CC_STAT_AREA].max())
        return ContactPixels(droplet, tuple(route), p.capture_key, self.binding.manifest_sha256,
                             self.radius, on_b, outer_c, nominal_c, inner_c, largest,
                             frozenset(occupied), frozenset(possible), front)
