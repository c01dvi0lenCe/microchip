"""Unregistered optical chip footprint and disposable, read-only movement tracks."""
from dataclasses import dataclass, replace
import math

import cv2
import numpy as np

from dmf.layout import GRID_ROWS, GRID_COLS, SIDE_RESERVOIR_SMALL
from .task_regions import TaskRegion
from .whole_chip_geometry import CORE_STRIDE, Tile, components, extract_tile, plan_tiles, stitch_core


@dataclass(frozen=True)
class ChipField:
    corners: tuple
    roi: tuple
    pitch: float

    def on_array(self,xy):
        pts=np.asarray(self.corners,np.float32)
        if cv2.pointPolygonTest(pts,tuple(xy),True)>=0:return True
        local=np.asarray(xy)-pts[0];horizontal=pts[1]-pts[0];vertical=pts[-1]-pts[0]
        col=float(local@horizontal)/float(horizontal@horizontal)*GRID_COLS
        row=float(local@vertical)/float(vertical@vertical)*GRID_ROWS
        return any(abs(col-(c+.5))<=.58 and abs(row-(r+.5))<=.58 for r,c in SIDE_RESERVOIR_SMALL)


def locate_field(image):
    """Find this board's copper core, then verify repeated electrode texture in both axes."""
    h,w=image.shape[:2];s=min(1.,1000/max(h,w))
    small=cv2.resize(image,None,fx=s,fy=s,interpolation=cv2.INTER_AREA)
    b,g,r=cv2.split(small.astype(np.int16))
    copper=np.uint8((r-g>14)&(r-b>22)&(r>52))*255
    copper=cv2.morphologyEx(copper,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
    cs,_=cv2.findContours(copper,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    fits=[]
    for c in sorted(cs,key=cv2.contourArea,reverse=True)[:4]:
        area=cv2.contourArea(c)
        if area<.035*copper.size:break
        filled=np.zeros_like(copper);cv2.drawContours(filled,[c],0,255,-1)
        k=max(5,round(.19*math.sqrt(area))|1)
        core=cv2.morphologyEx(filled,cv2.MORPH_OPEN,np.ones((k,k),np.uint8))
        edges,_=cv2.findContours(core,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        if not edges:continue
        edge=max(edges,key=cv2.contourArea);rect=cv2.minAreaRect(edge);a,d=rect[1]
        if min(a,d)<70 or min(a,d)/max(a,d)<.80 or cv2.contourArea(edge)/(a*d)<.85:continue
        quad=cv2.boxPoints(rect);quad=np.roll(quad,-int(np.argmin(quad.sum(axis=1))),axis=0)
        if quad[1,0]<quad[-1,0]:quad=quad[[0,3,2,1]]
        H=cv2.getPerspectiveTransform(quad,np.float32([[0,0],[399,0],[399,399],[0,399]]))
        gray=cv2.cvtColor(cv2.warpPerspective(small,H,(400,400)),cv2.COLOR_BGR2GRAY)
        high=gray.astype(np.float32)-cv2.GaussianBlur(gray,(0,0),3).astype(np.float32)
        def repeated(v):
            v=v[30:-30,30:-30]
            power=float(np.mean(v*v))
            if power<.4:return False
            return max(float(np.mean(v[:,n:]*v[:,:-n])) for n in range(18,23))/power>.15
        if not repeated(high) or not repeated(high.T):
            # Dark droplets can dominate the correlation even when the remaining
            # 20-cell texture is clear. Compare only pairs away from non-copper edges.
            visible=cv2.warpPerspective(copper,H,(400,400),flags=cv2.INTER_NEAREST)
            visible=cv2.erode(visible,np.ones((19,19),np.uint8))[30:-30,30:-30]!=0
            def exposed(v,m):
                v=v[30:-30,30:-30]
                for n in range(18,23):
                    pairs=m[:,n:] & m[:,:-n]
                    if np.count_nonzero(pairs)<.30*pairs.size:continue
                    left,right=v[:,n:][pairs],v[:,:-n][pairs]
                    energy=float(np.mean(left*left+right*right))*.5
                    if energy>=.4 and float(np.mean(left*right))>.15*energy:return True
                return False
            if not exposed(high,visible) or not exposed(high.T,visible.T):continue
        quad/=s;pitch=(a+d)/(40*s)
        if not 12<=pitch<=CORE_STRIDE/2:continue
        outer=quad.mean(axis=0)+(quad-quad.mean(axis=0))*1.37
        left,top=np.floor(outer.min(axis=0)).astype(int);right,bottom=np.ceil(outer.max(axis=0)).astype(int)
        # A visible core alone is insufficient to claim coverage of peripheral outlets.
        if left<0 or top<0 or right>w or bottom>h:continue
        l,t=max(0,int(left)),max(0,int(top))
        fits.append(ChipField(tuple(map(tuple,quad.tolist())),(l,t,min(w,int(right))-l,min(h,int(bottom))-t),pitch))
    return fits[0] if len(fits)==1 else None


def field_chunks(image,roi,predictor,cancelled):
    """One native tile per yield, never stitch tiles from different sources."""
    x,y,w,h=roi
    mask=np.zeros((h,w),np.uint8)
    for tile in plan_tiles(image.shape,roi):
        if cancelled():return None
        pred,=predictor.predict_batch([extract_tile(image,tile)])
        stitch_core(mask,pred,Tile(tile.core_x-x,tile.core_y-y,tile.core_w,tile.core_h))
        yield
    return [dict(p,centroid_px=(p['centroid_px'][0]+x,p['centroid_px'][1]+y),
                 bbox_xywh=(p['bbox_xywh'][0]+x,p['bbox_xywh'][1]+y,*p['bbox_xywh'][2:]))
            for p in components(mask)]


def field_parts(image,roi,predictor,cancelled):
    chunks=field_chunks(image,roi,predictor,cancelled)
    while True:
        try:next(chunks)
        except StopIteration as done:return done.value


def bodies(parts,field,roi):
    x,y,w,h=roi;p=field.pitch
    for part in parts:
        a,b,c,d=part['bbox_xywh'];area=part['area_px']
        if (field.on_array(part['centroid_px']) and .15*p*p<=area<=2.6*p*p
                and min(c,d)>=.27*p and max(c,d)/min(c,d)<3.0 and area/(c*d)>.43
                and a>x and b>y and a+c<x+w and b+d<y+h):
            yield part


@dataclass
class Track:
    region: TaskRegion
    xy: tuple
    area: float
    last: tuple | None = None
    tentative: bool = True
    missed: int = 0
    anonymous: bool = False


class MovingField:
    def __init__(self):
        self.field=None;self.tracks={};self.serial=0

    def _box(self,part):
        x,y,w,h=part['bbox_xywh'];p=self.field.pitch
        rw,rh=(min(CORE_STRIDE,max(math.ceil(2.15*p),math.ceil(a+.85*p))) for a in (w,h))
        l,t,bw,bh=self.field.roi
        return (round(max(l,min(l+bw-rw,x+(w-rw)/2))),round(max(t,min(t+bh-rh,y+(h-rh)/2))),rw,rh)

    def discover(self,parts,limit,*,roi=None,anonymous=False):
        candidates=list(bodies(parts,self.field,roi or self.field.roi))
        if len(candidates)>limit:return False
        known=tuple(t.xy for t in self.tracks.values())
        additions=[v for v in candidates if not any(math.dist(pt,v['centroid_px'])<1.05*self.field.pitch
                                                     for pt in known)]
        if len(known)+len(additions)>limit:return False
        for part in sorted(additions,key=lambda p:tuple(reversed(p['centroid_px']))):
            xy=tuple(part['centroid_px'])
            self.serial+=1;name=f'D{self.serial}'
            self.tracks[name]=Track(TaskRegion(name,self._box(part)),xy,part['area_px'],anonymous=anonymous)
        return True

    def follow(self,group,*,quiet_since=None):
        packet=group[0].packet;epoch,sdk=packet.capture_key;now=packet.timestamp_s;p=self.field.pitch
        self.preview_candidates={}
        choices={}
        previous_positions={k:t.xy for k,t in self.tracks.items()}
        for r in group:
            t=self.tracks[r.region_id]
            choices[r.region_id]=[part for part in bodies(r.components,self.field,r.roi)
                if r.data_valid and math.dist(part['centroid_px'],t.xy)<=.95*p
                and .48<=part['area_px']/t.area<=2.1]
        accepted=[];states={}
        for r in group:
            k=r.region_id;t=self.tracks[k];options=choices[k]
            previous=t.last
            if not r.data_valid:
                # A late or failed measurement is not a negative observation.
                t.tentative=True
                states[k]='unavailable'
                accepted.append(replace(r,components=()))
                continue
            if previous and previous[0]==epoch and (sdk<=previous[1] or now<=previous[2]):
                states[k]='uncertain'
                accepted.append(replace(r,components=()))
                continue
            gap=previous is None or previous[0]!=epoch or not 0<now-previous[2]<=.25
            candidate=options[0] if len(options)==1 else None
            if candidate:
                a,b,c,d=candidate['bbox_xywh']
                # An unsampled neighbor may have moved anywhere within its last window.
                for j,other in self.tracks.items():
                    x,y,w,h=other.region.roi
                    if j not in choices and a<x+w and x<a+c and b<y+h and y<b+d:
                        candidate=None;break
            if candidate:
                if (any(math.dist(candidate['centroid_px'],v['centroid_px'])<.4*p
                        for j,other in choices.items() if j!=k for v in other)
                    or any(a<=u<a+c and b<=v<b+d for j,(u,v) in previous_positions.items() if j!=k)):
                    candidate=None
            if candidate and gap and previous is not None:
                displacement=math.dist(candidate['centroid_px'],t.xy)
                ratio=candidate['area_px']/t.area
                # Long audit gaps can start tentative reacquisition only with an
                # unbroken quiet ROI and a new agreeing G4 mask. Not arrival evidence.
                quiet=(quiet_since or {}).get(k,math.inf)
                supported=(previous[0]==epoch and quiet<=previous[2] and displacement<=.18*p and .85<=ratio<=1.15)
                if displacement>.45*p or not .7<=ratio<=1.4 or (now-previous[2]>1. and not supported):
                    candidate=None
            if candidate is not None:
                # Display-only reacquisition: two corroborating real observations;
                # SDK adjacency belongs to the separate arrival/evidence gate.
                consistent=(math.dist(candidate['centroid_px'],t.xy)<=.45*p
                            and .7<=candidate['area_px']/t.area<=1.4)
                confirmed=not gap and not t.missed and (not t.tentative or consistent)
                t.last=(epoch,sdk,now);t.tentative=not confirmed;t.missed=0
                t.xy=tuple(candidate['centroid_px']);t.area=candidate['area_px']
                box=self._box(candidate)
                if max(abs(a-b) for a,b in zip(box,t.region.roi))>.12*p:
                    t.region=TaskRegion(k,box,t.region.epoch+1)
                states[k]=('unassociated' if t.anonymous else 'following') if confirmed else 'reconfirm'
                if not confirmed:self.preview_candidates[k]=candidate
            else:
                confirmed=False;t.missed+=1;t.tentative=True
                states[k]='uncertain'
            accepted.append(replace(r,components=(candidate,) if confirmed else ()))
        return tuple(accepted),states
