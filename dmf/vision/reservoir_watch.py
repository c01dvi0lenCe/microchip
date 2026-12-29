"""Pixel search near a nominated outlet. No electrode output or identity claims."""
from dataclasses import dataclass
import math

from dmf.layout import SIDE_RESERVOIR_LARGE, RESERVOIR_CONNECTIONS, cell_from_electrode_id, electrode_id
from .task_regions import TaskRegion, contains_roi
from .whole_chip_geometry import CORE_STRIDE


def outlet_cells(reservoir):
    cell=cell_from_electrode_id(reservoir)
    if cell not in SIDE_RESERVOIR_LARGE:
        raise ValueError('请选择侧边加样储液池，不是过渡电极或角部废液池')
    throat=RESERVOIR_CONNECTIONS[cell]
    first=RESERVOIR_CONNECTIONS[throat]
    second=tuple(2*b-a for a,b in zip(throat,first))
    return tuple(electrode_id(*c) for c in (throat,first,second))


def overlap(a,b):
    x,y,w,h=a;p,q,s,t=b
    return min(x+w,p+s)>max(x,p) and min(y+h,q+t)>max(y,q)


@dataclass(frozen=True)
class OutletSeed:
    reservoir: int
    first: tuple
    second: tuple
    bounds: tuple

    @property
    def pitch(self):return math.dist(self.first,self.second)

    def initial(self):
        outlet_cells(self.reservoir)
        pitch=self.pitch
        if not 12<=pitch<=CORE_STRIDE/2:
            raise ValueError('两点须是相邻核心电极的中心；当前间距不适合局部观察')
        x,y=self.first;dx=self.second[0]-x;dy=self.second[1]-y
        # Inlet face crosses the connected supply; include two downstream pitches.
        corners=[(x+a*dx-b*dy,y+a*dy+b*dx) for a in (-.85,2.85) for b in (-1.05,1.05)]
        left,top=map(math.floor,map(min,zip(*corners)))
        right,bottom=map(math.ceil,map(max,zip(*corners)))
        box=left,top,right-left+1,bottom-top+1
        if not contains_roi(self.bounds,box):raise ValueError('出口邻域不在当前画面或芯片框内，请重新核对两点')
        return TaskRegion(f'outlet{self.reservoir}',box)


@dataclass(frozen=True)
class PickedSeed:
    """A nominated, already dispensed droplet; its origin is unknown."""
    name: str
    point: tuple
    pitch: float
    bounds: tuple

    def initial(self):
        if not 12<=self.pitch<=CORE_STRIDE/2:raise ValueError('相邻电极中心间距无效')
        side=min(CORE_STRIDE,math.ceil(1.8*self.pitch))
        x,y=self.point
        box=(round(x-side/2),round(y-side/2),side,side)
        if not contains_roi(self.bounds,box):raise ValueError('液滴小框超出观察范围')
        return TaskRegion(self.name,box)


def mix_region_id(seeds):
    seeds=list(seeds)
    if all(isinstance(s,OutletSeed) for s in seeds):
        return 'mix'+'_'.join(str(i) for i in sorted(s.reservoir for s in seeds))
    return 'mix_'+'_'.join(sorted(s.initial().region_id for s in seeds))


def small_sliver(part, reference):
    """A small, thin or sparsely filled fragment is not an intact tracked body."""
    _,_,w,h=part['bbox_xywh']
    return (part['area_px']<.5*reference and
            (max(w,h)>3*min(w,h) or part['area_px']<.35*w*h))


class OutletWatch:
    """One tentative detached body per outlet. Ambiguity never switches identity."""
    def __init__(self,seed,*,continuous_move=False):
        self.seed=seed;self.region=seed.initial();self.center=None;self.area=None
        self.state='waiting';self.pending=None;self.last=None;self.accepted=()
        self.continuous_move=continuous_move;self.recheck_until=None

    def block(self,reason):
        self.state=reason;self.pending=None;self.accepted=()

    def observe(self,region,parts,*,source,frame_id,seconds,fresh=True):
        self.accepted=()
        previous=self.last
        if self.continuous_move and self.state in ('lost','ambiguous','conflict'):return
        if self.last is not None and self.last[0]!=source:
            old=self.last[0]
            same_camera=(isinstance(source,tuple) and isinstance(old,tuple) and len(old)==len(source)==3
                         and old[0]==source[0] and old[2]==source[2] and source[1]>old[1])
            if self.continuous_move and self.center is not None:
                if (not same_camera or self.state!='following' or
                        not 0<seconds-self.last[2]<=1.0):
                    self.block('lost');return
                self.recheck_until=self.last[2]+1.25
                self.last=None;self.pending=None;self.state='reconfirm'
            else:self.__init__(self.seed,continuous_move=self.continuous_move)
        if region!=self.region or (self.last and frame_id<=self.last[1]):return
        if self.state in ('lost','ambiguous','conflict'):return
        if not fresh or not math.isfinite(seconds):
            self.pending=None;return
        if self.last and seconds<=self.last[2]:
            self.pending=None;return
        if self.last and not 0<seconds-self.last[2]<=.25:
            self.pending=None
            if self.center is not None:
                if not self.continuous_move or self.state!='following' or seconds-self.last[2]>.5:
                    self.block('lost');return
                self.state='reconfirm';self.recheck_until=self.last[2]+.65
        self.last=(source,frame_id,seconds)
        pitch=self.seed.pitch;x,y,w,h=region.roi
        candidates=[]
        for p in parts:
            a,b,c,d=p['bbox_xywh'];area=p['area_px'];center=tuple(p['centroid_px'])
            if not .12*pitch**2<=area<=2.5*pitch**2:continue
            if a<=x or b<=y or a+c>=x+w or b+d>=y+h:continue
            if self.area and small_sliver(p,self.area):continue
            if self.center is None and isinstance(self.seed,PickedSeed):
                u,v=self.seed.point
                if not (a<=u<a+c and b<=v<b+d and math.dist(center,(u,v))<=.55*pitch):continue
            elif self.center is None:
                # A separated component must be on the array side of the outlet.
                progress=sum((q-u)*(v-u) for q,u,v in zip(center,self.seed.first,self.seed.second))/pitch**2
                if progress<-.25:continue
            candidates.append((center,area,p))
        if len(candidates)>1:
            if self.center is not None:self.block('ambiguous')
            else:self.state='multiple';self.pending=None
            return
        if not candidates:
            self.pending=None
            if self.center is not None:self.block('lost')
            else:self.state='waiting'
            return
        center,area,part=candidates[0]
        if self.state=='reconfirm':
            if (seconds>self.recheck_until or math.dist(self.center,center)>.45*pitch
                    or not .7<=area/self.area<=1.4):
                self.block('lost');return
            prior=self.pending;self.pending=(center,area)
            if (prior is None or previous is None or previous[:2]!=(source,frame_id-1)
                    or math.dist(prior[0],center)>.3*pitch):return
            self.recheck_until=None;self.pending=None
        elif self.center is None:
            previous=self.pending;self.pending=(center,area);self.state='candidate'
            if previous is None or math.dist(previous[0],center)>.8*pitch or not .5<=area/previous[1]<=2:return
        elif math.dist(self.center,center)>.85*pitch or not .5<=area/self.area<=2:
            self.block('ambiguous');return
        self.center=center;self.area=area;self.state='following'
        self.accepted=(part,)
        picked=isinstance(self.seed,PickedSeed)
        side=min(CORE_STRIDE,math.ceil((1.8 if picked else 3)*pitch))
        old_center=(x+w/2,y+h/2)
        if picked:
            l,t,bw,bh=part['bbox_xywh']
            clearance=min(l-x,t-y,x+w-l-bw,y+h-t-bh)
            if clearance>=.20*pitch and math.dist(old_center,center)<.15*pitch:return
            nw=max(side,min(CORE_STRIDE,math.ceil(bw+.65*pitch)))
            nh=max(side,min(CORE_STRIDE,math.ceil(bh+.65*pitch)))
            box=(round(l+(bw-nw)/2),round(t+(bh-nh)/2),nw,nh)
        else:
            if (w,h)==(side,side) and math.dist(old_center,center)<.22*pitch:return
            box=(round(center[0]-side/2),round(center[1]-side/2),side,side)
        if not contains_roi(self.seed.bounds,box):self.block('lost');return
        self.region=TaskRegion(region.region_id,box,epoch=region.epoch+1)


@dataclass
class MixWindow:
    """Shared view of an intended encounter; count shapes, never infer homogeneity."""
    region: TaskRegion
    pitch: float
    source: tuple
    state: str = 'awaiting'
    reference_areas: tuple = ()
    accepted: tuple = ()
    ignored_slivers: int = 0
    locations: tuple = ()
    bounds: tuple | None = None
    target: tuple | None = None
    fit_frames: int = 0

    @classmethod
    def near_pair(cls, tracks, source, frame_id, seconds, target):
        if len(tracks)!=2:return None
        a,b=tracks
        if not all(t.state=='following' and t.last==(source,frame_id,seconds) for t in tracks):return None
        pitch=max(t.seed.pitch for t in tracks)
        picked=all(isinstance(t.seed,PickedSeed) for t in tracks)
        near_target,near_each_other=(1.4,2.15) if picked else (2.8,4.2)
        if (target is None or any(math.dist(t.center,target)>near_target*pitch for t in tracks)
                or math.dist(a.center,b.center)>near_each_other*pitch or a.seed.bounds!=b.seed.bounds):return None
        pad=math.ceil(1.9*pitch)
        x0,y0=map(math.floor,map(min,zip(a.center,b.center,target)))
        x1,y1=map(math.ceil,map(max,zip(a.center,b.center,target)))
        bx,by,bw,bh=a.seed.bounds
        x,y=max(bx,x0-pad),max(by,y0-pad)
        right,bottom=min(bx+bw,x1+pad+1),min(by+bh,y1+pad+1)
        box=(x,y,right-x,bottom-y)
        if not all(contains_roi(box,t.region.roi) for t in tracks):return None
        return cls(TaskRegion(mix_region_id(t.seed for t in tracks),box),pitch,source,
                   reference_areas=tuple(t.area for t in tracks),locations=tuple(t.center for t in tracks),
                   bounds=a.seed.bounds,target=tuple(target))

    def _fit_view(self,bodies):
        if self.bounds is None:return
        x,y,w,h=self.region.roi
        boxes=[p['bbox_xywh'] for p in bodies]
        if len(bodies)==2 and self.target is not None:boxes.append((*self.target,1,1))
        l=min(a for a,_,_,_ in boxes);t=min(b for _,b,_,_ in boxes)
        r=max(a+c for a,_,c,_ in boxes);b=max(v+d for _,v,_,d in boxes)
        # Keep room for deformation on the next frame. Shrink on repeated complete
        # observations only, and choose a single native tile when both shapes fit.
        pad=math.ceil(.45*self.pitch)
        def extent(span):
            need=span+2*pad
            if need<=CORE_STRIDE:return CORE_STRIDE
            return math.ceil(need/64)*64
        bw,bh=extent(r-l),extent(b-t)
        bx,by,maxw,maxh=self.bounds
        bw,bh=min(maxw,bw),min(maxh,bh)
        clearance=min(l-x,t-y,x+w-r,y+h-b)
        if (bw,bh)==(w,h) and clearance>=.28*self.pitch:
            self.fit_frames=0;return
        if bw<w or bh<h:
            self.fit_frames+=1
            if self.fit_frames<3 and clearance>=.28*self.pitch:return
        a=min(max(bx,round((l+r-bw)/2)),bx+maxw-bw)
        v=min(max(by,round((t+b-bh)/2)),by+maxh-bh)
        box=(a,v,bw,bh)
        if box!=self.region.roi and all(contains_roi(box,p['bbox_xywh']) for p in bodies):
            self.region=TaskRegion(self.region.region_id,box,self.region.epoch+1)
        self.fit_frames=0

    def observe(self, parts, source, fresh):
        self.accepted=();self.ignored_slivers=0
        if not fresh:
            self.fit_frames=0
            self.state='unavailable';return
        if source!=self.source:
            self.fit_frames=0
            # Preview -> recording may restart the SDK counter at the same geometry.
            # Keep the fixed pixel box, but do not carry an observed shape over the boundary.
            if source[0]==self.source[0] and source[2:]==self.source[2:] and source[1]>self.source[1]:
                self.source=source
            self.state='unavailable';return
        x,y,w,h=self.region.roi
        bodies=[p for p in parts if p['area_px']>=.12*self.pitch**2]
        if self.reference_areas:
            reference=min(self.reference_areas)
            kept=[p for p in bodies if not small_sliver(p,reference)]
            self.ignored_slivers=len(bodies)-len(kept);bodies=kept
        clipped=any(a<=x or b<=y or a+c>=x+w or b+d>=y+h for a,b,c,d in (p['bbox_xywh'] for p in bodies))
        if clipped:self.state='clipped'
        else:self.state={0:'empty',1:'one_contour',2:'two_contours'}.get(len(bodies),'ambiguous')
        if self.state not in ('one_contour','two_contours'):
            self.fit_frames=0;return
        xy=tuple(tuple(p['centroid_px']) for p in bodies)
        if self.reference_areas and self.locations:
            ratio=sum(p['area_px'] for p in bodies)/sum(self.reference_areas)
            if len(xy)==len(self.locations)==2:
                jump=min(max(math.dist(u,v) for u,v in zip(self.locations,order)) for order in (xy,xy[::-1]))
            else:
                mid=lambda points:tuple(sum(axis)/len(points) for axis in zip(*points))
                jump=math.dist(mid(self.locations),mid(xy))
            if not .67<=ratio<=1.5 or jump>1.15*self.pitch:
                self.fit_frames=0;self.state='unmatched';return
        self.accepted=tuple(bodies);self.locations=xy
        self._fit_view(bodies)
