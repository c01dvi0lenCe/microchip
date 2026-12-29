"""Pre-motion copper contours for optical-only A/B/C contact review."""
import cv2
import numpy as np


def copper_bounds(reference, centre, pitch):
    """Bracket a visible copper island using only the unoccupied, pre-request image."""
    x,y=centre
    contrast=reference[:,:,2].astype(np.int16)-reference[:,:,1]
    core=int(np.median(contrast[y-4:y+5,x-4:x+5]))
    candidates=[]
    for level in range(1,1+int(.8*core)):
        _,labels,stats,_=cv2.connectedComponentsWithStats((contrast>=level).astype(np.uint8))
        label=labels[y,x]
        if not label:continue
        l,t,w,h,area=stats[label]
        if (min(l,t)>0 and l+w<reference.shape[1] and t+h<reference.shape[0] and
                .65*pitch**2<area<1.20*pitch**2 and max(w,h)<1.23*pitch and min(w,h)>.80*pitch):
            candidates.append((level,(labels==label).astype(np.uint8)))
    if len(candidates)<3:raise ValueError('cannot isolate reference copper island')
    outer=cv2.dilate(candidates[0][1],np.ones((3,3),np.uint8))
    inner=cv2.erode(candidates[-1][1],np.ones((3,3),np.uint8))
    nominal=candidates[len(candidates)//2]
    return outer,nominal[1],inner,[candidates[0][0],nominal[0],candidates[-1][0]]


def rc(k):
    return divmod(k-1,20)


def clearance(i,j):
    return max(abs(a-b) for a,b in zip(rc(i),rc(j)))


def validate_routes(routes):
    if not 1<=len(routes)<=6:
        raise ValueError('每组需要 1 至 6 个移动滴')
    for route in routes:
        if (len(route)!=3 or len(set(route))!=3 or
                any(type(i) is not int or not 1<=i<=400 for i in route) or
                any(sum(abs(u-v) for u,v in zip(rc(i),rc(j)))!=1 for i,j in zip(route,route[1:]))):
            raise ValueError('每条路线必须是三个不同的相邻核心电极 A-B-C')
    if any(clearance(i,j)<=1 for n,r in enumerate(routes) for s in routes[n+1:] for i in r for j in s):
        raise ValueError('本步多条路线的接触区域或安全邻域冲突，请分组')


class ContactGeometry:
    def __init__(self,grid,pitch,route,image,all_routes):
        a,b,c=route
        points=np.vstack([grid.polygon(k) for k in route])
        self.origin=np.floor(points.min(axis=0)-pitch*.55).astype(int)
        right,bottom=np.ceil(points.max(axis=0)+pitch*.55).astype(int)
        x,y=self.origin
        if min(x,y)<0 or right>image.shape[1] or bottom>image.shape[0]:
            raise ValueError('电极参考区不完整')
        ref=image[y:bottom,x:right]
        def extract(cell):
            centre=np.rint(grid.polygon(cell).mean(axis=0)-self.origin).astype(int)
            return copper_bounds(ref,centre,pitch)
        _,b_inner,_,_=extract(b)
        outer,nominal,inner,self.levels=extract(c)
        self.masks=(b_inner,outer,nominal,inner)
        row,col=rc(b);dr,dc=np.array(rc(c))-[row,col]
        side=next((cell for s in (2,-2,3,-3) for r,k in [(row+dc*s,col-dr*s)]
                   if 0<=r<20 and 0<=k<20 for cell in [20*r+k+1]
                   if all(clearance(cell,z)>=2 for path in all_routes for z in path)),None)
        if side is None:raise ValueError('缺少独立的静止参考区')
        ax,ay=np.rint(grid.polygon(side).mean(axis=0)).astype(int)
        rad=round(.62*pitch);self.margin=min(6,max(2,round(pitch*.15)))
        self.box=(ax-rad,ay-rad,ax+rad,ay+rad)
        l,t,r,b=self.box;m=self.margin
        if min(l,t)<m or r+m>image.shape[1] or b+m>image.shape[0]:raise ValueError('参考区越界')
        self.template=cv2.cvtColor(image[t:b,l:r],cv2.COLOR_BGR2GRAY)
        if self.template.std()<1:raise ValueError('静止参考区缺少纹理')

    def measure(self,image,origin,body):
        l,t,r,b=self.box;m=self.margin
        gray=cv2.cvtColor(image[t-m:b+m,l-m:r+m],cv2.COLOR_BGR2GRAY)
        _,score,_,off=cv2.minMaxLoc(cv2.matchTemplate(gray,self.template,cv2.TM_CCOEFF_NORMED))
        shift=np.asarray(off)-m
        if score<.92 or max(abs(shift))>=m:return None
        x,y=origin-self.origin-shift;h,w=body.shape
        bh,bw=self.masks[0].shape
        if x<0 or y<0 or x+w>bw or y+h>bh:return None
        return tuple(int(np.count_nonzero(body & mask[y:y+h,x:x+w])) for mask in self.masks)


def component_pixels(observation):
    if not observation.data_valid or observation.mask is None or len(observation.components)!=1:return None
    part=observation.components[0]
    x,y,rw,rh=observation.roi;l,t,w,h=map(int,part['bbox_xywh'])
    if (l<=x or t<=y or l+w>=x+rw or t+h>=y+rh or observation.mask.shape!=(rh,rw)):return None
    n,labels,stats,_=cv2.connectedComponentsWithStats(observation.mask)
    idx=part['component_id']
    if not 0<idx<n or stats[idx].tolist()!=[l-x,t-y,w,h,part['area_px']]:return None
    return np.array((l,t)),labels[t-y:t-y+h,l-x:l-x+w]==idx
