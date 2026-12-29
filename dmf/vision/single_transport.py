"""Single named body on a fixed route. All decisions are read-only hypotheses."""
from dataclasses import asdict, dataclass
import math

import cv2
import numpy as np

from dmf.experiment.evidence import EvidenceWindow
from .contracts import DropletState as S
from .design_registration import project
from .features import transport_projection
from .shadow_barrier import Contact, ShadowBarrier


@dataclass(frozen=True)
class SpatialSample:
    x_px:float
    y_px:float
    x_mm:float
    y_mm:float
    area_px:int
    area_b_px:int
    on_a_px:int
    on_b_px:int
    rho_b:float
    eta_a:float
    eta_b:float
    d_b_mm:float
    progress:float
    in_b:bool


class TransportGeometry:
    """Native pixel areas; transform the pixel centroid into Gerber mm for motion."""
    def __init__(self, polygons, image_size, image_to_design_mm, centers_mm):
        self.polygons=polygons;self.size=image_size;self.h=image_to_design_mm
        self.centers=centers_mm;self.cache={}

    def raster(self,eid):
        if eid not in self.cache:
            p=np.asarray(self.polygons[eid],np.float64)
            lo=np.floor(p.min(axis=0)).astype(int);hi=np.ceil(p.max(axis=0)).astype(int)+1
            if np.any(lo<0) or np.any(hi>self.size):raise ValueError("incomplete electrode in sensor field")
            m=np.zeros(tuple((hi-lo)[::-1]),np.uint8)
            cv2.fillPoly(m,[np.rint((p-lo)*256).astype(np.int32)],1,shift=8)
            area=int(m.sum())
            if not area:raise ValueError("empty electrode")
            self.cache[eid]=(lo,hi,m,area)
        return self.cache[eid]

    def measure(self,body,origin,a,b):
        if body is None or body.ndim!=2:return None
        yy,xx=np.nonzero(body)
        if not len(xx):return None
        origin=np.asarray(origin,int);end=origin+body.shape[::-1]
        if np.any(origin<0) or np.any(end>self.size):return None
        def overlap(e):
            lo,hi,m,area=self.raster(e);l=np.maximum(lo,origin);r=np.minimum(hi,end)
            if np.any(l>=r):return 0,area
            x,y=l-origin;u,v=l-lo;w,h=r-l
            return int(np.count_nonzero(body[y:y+h,x:x+w] & (m[v:v+h,u:u+w]!=0))),area
        na,_=overlap(a);nb,ab=overlap(b)
        xy=tuple(map(float,origin+[xx.mean(),yy.mean()]));mm=project([xy],self.h)[0]
        inside=cv2.pointPolygonTest(np.asarray(self.polygons[b],np.float32),xy,False)>=0
        return SpatialSample(*xy,*map(float,mm),len(xx),ab,na,nb,nb/ab,na/len(xx),nb/len(xx),
            math.dist(mm,self.centers[b]),transport_projection(mm,self.centers[a],self.centers[b]).progress_fraction,inside)


@dataclass(frozen=True)
class Rules:
    version:str="single-BC-development-v1"
    eta_arr:float=2/3
    min_frames:int=ShadowBarrier.MIN_FRAMES
    span_s:float=ShadowBarrier.MIN_SPAN_NS/1e9
    gap_s:float=ShadowBarrier.MAX_GAP_NS/1e9
    age_ns:int=ShadowBarrier.MAX_AGE_NS
    centroid_span_mm:float=.5
    eta_span:float=.15
    min_area_ratio:float=.48
    max_area_ratio:float=2.1
    stationary_mm_s:float=.2


class SingleStepSeries:
    def __init__(self,context,droplet,route,epoch,*,policy="B",rules=Rules()):
        if policy not in ("B","C"):raise ValueError("select B or C")
        if len(route) not in (2,3) or len(set(route))!=len(route) or not all(type(i) is int and 1<=i<=400 for i in route):
            raise ValueError("invalid core transport step")
        if any(sum(abs(u-v) for u,v in zip(divmod(a-1,20),divmod(b-1,20)))!=1 for a,b in zip(route,route[1:])):
            raise ValueError("route must be adjacent")
        self.context=context;self.droplet=droplet;self.route=tuple(route);self.epoch=epoch;self.policy=policy;self.rules=rules
        win=(rules.min_frames,rules.span_s,rules.gap_s)
        self.b=EvidenceWindow(*win,rules.centroid_span_mm,rules.eta_span);self.c=EvidenceWindow(*win)
        self.clear=EvidenceWindow(*win);self.last=None;self.previous=None;self.latest=None

    def invalidate(self):
        for w in (self.b,self.c,self.clear):w.reset()
        self.previous=None;self.latest=None

    def tick(self,now_ns):
        if self.latest and not 0<=now_ns-self.latest["receive_ns"]<=self.rules.age_ns:self.invalidate()

    def observe(self,sdk,ns,used,sample,contact,possible,*,in_step,safe,why="",source=None):
        r=self.rules;context=self.context
        row=dict(context=context,id=self.droplet,a=self.route[0],b=self.route[1],c=self.route[2] if len(self.route)==3 else None,
            epoch=self.epoch,sdk=sdk,receive_ns=ns,used_ns=used,age_ms=(used-ns)/1e6,rule=r.version,policy=self.policy,
            **{k:None for k in SpatialSample.__dataclass_fields__},state=S.UNKNOWN.value,valid=False,
            contact=None,b_candidate=None,b_confirmed=False,c_first=False,c_confirmed=False,
            b_frames=0,c_frames=0,source_status="unknown",clear_frames=0,switch_b=False,switch_c=False,
            switch_selected=False,terminal_complete=False,reason=why,control_output=False)
        prior=self.latest
        if source is not None and source!=(context,self.droplet,self.epoch):
            self.invalidate();row["reason"]="foreign_context";return row
        if self.last and (sdk<=self.last[0] or ns<=self.last[1]):
            self.invalidate();row["reason"]="old_or_duplicate";return row
        if self.last and (sdk!=self.last[0]+1 or ns-self.last[1]>r.gap_s*1e9):self.invalidate();prior=None
        self.last=(sdk,ns)
        if not 0<=used-ns<=r.age_ns or sample is None:
            self.invalidate();row["reason"]=why or ("over_age" if used-ns>r.age_ns else "invalid_observation");return row
        prev=self.previous
        if prev and not r.min_area_ratio<=sample.area_px/prev[0].area_px<=r.max_area_ratio:
            self.invalidate();row["reason"]="area_discontinuity";return row
        self.previous=(sample,ns)
        b_candidate=sample.in_b and sample.eta_b>=r.eta_arr
        arrived=self.b.observe(context,sdk,ns/1e9,b_candidate and in_step,(sample.x_mm,sample.y_mm),sample.eta_b)
        has_c=len(self.route)==3
        touching=has_c and contact is Contact.SUFFICIENT and in_step
        c_ok=self.c.observe(context,sdk,ns/1e9,touching)
        free=self.clear.observe(context,sdk,ns/1e9,possible is not None and self.route[0] not in possible)
        state=S.UNKNOWN
        if arrived:state=S.ARRIVED
        elif prev and in_step:
            old,t=prev
            if sample.eta_b>0 and not b_candidate:state=S.PARTIAL
            elif math.dist((old.x_mm,old.y_mm),(sample.x_mm,sample.y_mm))/((ns-t)/1e9)<=r.stationary_mm_s:state=S.STATIONARY
            elif sample.progress>old.progress:state=S.MOVING
        bk=bool(arrived and safe and has_c);ck=bool(c_ok and safe and has_c)
        row.update(asdict(sample),valid=True,contact=contact.value if has_c else None,b_candidate=b_candidate,
            b_confirmed=arrived,c_first=bool(touching and (not prior or not prior["c_frames"])),c_confirmed=c_ok,
            state=state.value,b_frames=self.b.count,c_frames=self.c.count,clear_frames=self.clear.count,
            source_status="unknown" if possible is None else "occupied" if sample.on_a_px else "possibly_occupied"
                if self.route[0] in possible else "clear_confirmed_candidate" if free else "clear_candidate",
            switch_b=bk,switch_c=ck,switch_selected=bk if self.policy=="B" else ck,
            terminal_complete=bool(not has_c and arrived and safe),reason=why or ("observed" if in_step else "awaiting_B_applied"))
        self.latest=row
        return row
