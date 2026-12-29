"""Read-only positional observations for the blue and dark-green bench dyes, not drop IDs."""
from collections import deque

import cv2
import numpy as np

from dmf.layout import SIDE_RESERVOIR_LARGE, cell_from_electrode_id, electrode_id
from .auto_move import locate_field
from .shadow_step import CoreGrid

PRESENT,CLEAR,UNKNOWN,SPANNING='可见','未见','不确定','覆盖但跨格'
POOLS=tuple(sorted(electrode_id(*p) for p in SIDE_RESERVOIR_LARGE))
AGE_NS=250_000_000
PITCH=24
RULE_VERSION='array_sites_blue_darkgreen_v2'


def _dark_green(b,g,r,copper):
    # The loaded green reservoirs are almost black. Require a coherent green cast
    # across a compact body on a well-exposed board, not just low intensity.
    core=copper[3*PITCH:23*PITCH,3*PITCH:23*PITCH]
    if np.count_nonzero(core)<.25*core.size:return None
    dark=(b<32)&(g<50)&(r<32)
    seeds=dark&(cv2.subtract(g,cv2.max(b,r))>=4)
    if np.count_nonzero(seeds)<PITCH*PITCH*.25:return None
    count,labels,stats,_=cv2.connectedComponentsWithStats(dark.view(np.uint8))
    votes=np.bincount(labels[seeds],minlength=count)
    area=stats[:,cv2.CC_STAT_AREA]
    w,h=stats[:,cv2.CC_STAT_WIDTH],stats[:,cv2.CC_STAT_HEIGHT]
    good=(votes>=.75*area)&(area>=.35*PITCH**2)&(w<=4.5*PITCH)&(h<=4.5*PITCH)&(area>=.45*w*h)
    good[0]=False
    return good[labels] if np.any(good) else None


def rectify(image,*,with_transform=False):
    field=locate_field(image)
    if field is None:raise ValueError('未定位芯片，请核对照明、方向及完整画幅')
    scale=np.float64([[PITCH,0,3*PITCH],[0,PITCH,3*PITCH],[0,0,1]])
    transform=scale@CoreGrid(field.corners).forward
    rect=cv2.warpPerspective(image,transform,(26*PITCH,26*PITCH))
    return (rect,transform) if with_transform else rect


def measure(rect,targets):
    b,g,r=cv2.split(rect)
    # All differences are tested against positive thresholds; saturated uint8
    # subtraction is equivalent to signed subtraction here without widening the image.
    dye=(cv2.subtract(b,r)>12)&(r<52)&(g<70)
    copper=(r>52)&(cv2.subtract(r,g)>14)&(cv2.subtract(r,b)>22)
    green=_dark_green(b,g,r,copper)
    if green is not None:dye|=green
    _,labels,stats,centers=cv2.connectedComponentsWithStats(dye.view(np.uint8))
    targets=set(targets);requested=sorted(targets.union(POOLS))
    rc=np.array([cell_from_electrode_id(i) for i in requested])+3
    def tiles(arr):
        return arr.reshape(26,PITCH,26,PITCH).transpose(0,2,1,3)[rc[:,0],rc[:,1]]
    patches=tiles(labels)
    cover=(patches!=0).mean((1,2));middle=(patches[:,5:-5,5:-5]!=0).mean((1,2))
    clean=tiles(copper)[:,5:-5,5:-5].mean((1,2))
    def at(j,pool):
        if middle[j]>=.70 and cover[j]>=.35:
            tile=patches[j]
            ids,n=np.unique(tile[tile!=0],return_counts=True)
            k=ids[n.argmax()]
            if np.max(n)/max(1,n.sum())<.9:return UNKNOWN
            if pool:return PRESENT
            cx,cy=centers[k]
            y,x=rc[j]*PITCH
            if x<=cx<x+PITCH and y<=cy<y+PITCH:
                return PRESENT if max(n)/stats[k,4]>=2/3 else SPANNING
        if cover[j]<.10 and clean[j]>=.65:return CLEAR
        return UNKNOWN
    return ({i:at(j,True) for j,i in enumerate(requested) if i in POOLS},
            {i:at(j,False) for j,i in enumerate(requested) if i in targets})


class Window:
    def __init__(self):
        self.rows=deque(maxlen=256)
    def valid(self,now):
        return bool(self.rows and 0<=now-self.rows[-1][3]<=AGE_NS)
    def add(self,context,epoch,frame,ns,now,observations):
        if not 0<=now-ns<=AGE_NS:
            self.rows.clear();return
        row=(context,epoch,frame,ns,observations)
        if self.rows:
            last=self.rows[-1]
            if row[:4]==last[:4]:return
            if last[:2]==row[:2] and (frame<=last[2] or ns<=last[3]):
                self.rows.clear();return
            if (last[:2]!=row[:2] or frame!=last[2]+1 or not 0<ns-last[3]<=AGE_NS):
                self.rows.clear()
        self.rows.append(row)
        while len(self.rows)>5 and ns-self.rows[1][3]>=250_000_000:
            self.rows.popleft()
    def stable(self):
        if len(self.rows)<5 or self.rows[-1][3]-self.rows[0][3]<250_000_000:return {}
        return {i:v for i,v in self.rows[-1][4].items() if v!=UNKNOWN
                and all(r[4].get(i)==v for r in self.rows)}
