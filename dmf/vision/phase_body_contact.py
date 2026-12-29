"""Read-only optical observations at planned sites; not identity or release evidence."""
from collections import Counter
from time import perf_counter_ns

import cv2
import numpy as np

from .contact_geometry import copper_bounds
from .empty_board import BackgroundMismatch, check_pose, pose
from .live_array_sites import AGE_NS, CLEAR, PITCH as P, PRESENT, SPANNING, UNKNOWN


RULE = 'phase_body_optical_handoff_v2_per_task'
HIT, MISS, EDGE, NA = '光学接触', '未见接触', '边界不确定', '不适用'


def destinations(routes, phase):
    """Immediate next commanded cell only. A wait is not a contact request."""
    out = {}
    for drop, route in routes.items():
        if not route or phase < 0:
            continue
        b = route[min(phase, len(route)-1)]
        if b is None:
            continue
        c = route[phase+1] if phase+1 < len(route) else None
        reason = '终点' if c is None or all(i == b for i in route[phase+1:]) else '本拍等待' if c == b else ''
        out[drop] = (b, None if reason else c, reason)
    return out


def origin(i):
    r,c = divmod(i-1,20)
    return (c+3)*P, (r+3)*P


class CopperReference:
    """Use only a previously clear image of C in this setup, never fit teeth to a drop."""
    def __init__(self):
        self.key = None
        self.revision = 0

    def prepare(self, key, rect, transform, components, hints, supplied=None, *, source=None, deadline=None):
        current = pose(transform)
        self.deadline=deadline
        if self.key == key:
            try:
                check_pose(self.anchor, current)
                return
            except BackgroundMismatch:
                pass
        self.key, self.anchor, self.cache = key, current, {}
        self.revision += 1
        self.image = (supplied if supplied is not None else rect).copy()
        self.clear = set()
        self.clear_native = set()
        native_pitch=np.linalg.norm(current[1]-current[0])/20
        self.scale=min(4,max(1,int(native_pitch/P))) if source is not None else 1
        self.native=(cv2.warpPerspective(source,np.diag([self.scale,self.scale,1.])@transform,
                         (26*P*self.scale,26*P*self.scale)) if self.scale>1 else None)
        labels = components[1]
        for i in range(1,401):
            x,y = origin(i)
            if hints.get(i)==CLEAR and not labels[y:y+P,x:x+P].any():
                self.clear_native.add(i)
            if supplied is not None or i in self.clear_native:
                self.clear.add(i)

    def bounds(self, i):
        if i not in self.clear:
            return None
        if i not in self.cache:
            if self.deadline is not None and perf_counter_ns()>=self.deadline:return None
            x,y = origin(i); x -= P//2; y -= P//2
            scales=(self.scale,1) if self.native is not None and i in self.clear_native else (1,)
            for s in scales:
                ref=self.image if s==1 else self.native
                patch=ref[y*s:(y+2*P)*s,x*s:(x+2*P)*s]
                try:outer,_,inner,_=copper_bounds(patch,(P*s,P*s),P*s)
                except ValueError:continue
                if s>1:
                    # Keep every possibly copper pixel outside and only unanimously
                    # copper pixels inside when mapping back to the G4 mask grid.
                    outer=outer.reshape(2*P,s,2*P,s).max((1,3))
                    inner=inner.reshape(2*P,s,2*P,s).min((1,3))
                self.cache[i]=(x,y,outer,inner)
                break
            else:self.cache[i]=None
        return self.cache[i]


def review_cohort(tasks, frame, limit=16):
    """Rotate full reviews, including already-ready sites; never park a fast drop."""
    names=tuple(n for n,(b,_,_) in tasks.items() if 1<=b<=400)
    if len(names)<=limit:return frozenset(names)
    offset=(frame % ((len(names)+limit-1)//limit))*limit
    return frozenset(names[offset:offset+limit])


def inspect_sites(components, hints, sites, tasks, copper=None, excluded=(), *, cohort=None, previous=None, renew=()):
    _,labels,stats,centres = components
    result,claims = {},{}
    counts = Counter(b for b,_,_ in tasks.values())
    for name,(b,c,why) in tasks.items():
        row = result[name] = dict(b=b,c=c,next_reason=why,body=UNKNOWN,covered=False,contact=NA if c is None else UNKNOWN,
                                  reference_revision=getattr(copper,'revision',0),
                                  rho_b=None,eta_b=None,centroid=None,reason='未识别独立主体')
        if not 1<=b<=400 or b in excluded or counts[b]!=1:
            continue
        x,y=origin(b)
        tile=labels[y:y+P,x:x+P]
        ids,n=np.unique(tile[tile!=0],return_counts=True)
        if not len(ids):
            if hints.get(b)==CLEAR:row.update(body=CLEAR,reason='目标格未见液滴')
            elif sites.get(b)==PRESENT and hints.get(b)==PRESENT:
                row.update(body=PRESENT,covered=True,reason='独立局部掩膜')
            continue
        k=int(ids[n.argmax()]); votes=int(n.max())
        if votes<.90*n.sum():continue
        bx,by,w,h,area=map(int,stats[k])
        cx,cy=map(float,centres[k])
        eta,rho=votes/area,votes/P**2
        row.update(eta_b=eta,rho_b=rho,centroid=(cx,cy))
        # If one body is claimed by two targets, neither is identifiable there.
        if votes>=.22*P**2:claims.setdefault(k,[]).append(name)
        if bx<=0 or by<=0 or bx+w>=labels.shape[1] or by+h>=labels.shape[0]:continue
        # A rectangular bounding box can clip the corner of a censored tile
        # without the droplet reaching it. Inspect the actual mask plus a pixel guard.
        if any((labels[top-1:top+P+1,left-1:left+P+1]==k).any()
               for i in excluded if 1<=i<=400 for left,top in (origin(i),)):
            row['reason']='掩膜触及遮罩边界'
            continue
        # Do not certify a reservoir neck, an elongated bridge, or an adjoining body.
        centered=x<=cx<x+P and y<=cy<y+P
        contained=bx>x-P/2 and by>y-P/2 and bx+w<x+1.5*P and by+h<y+1.5*P
        compact=(x+P/4<=cx<x+3*P/4 and y+P/4<=cy<y+3*P/4 and contained
                 and rho>=2/3 and (tile[P//4:3*P//4,P//4:3*P//4]==k).all())
        if hints.get(b) in (PRESENT,SPANNING):
            if centered and eta>=2/3 and sites.get(b)==PRESENT:
                row.update(body=PRESENT,covered=True,reason='主体在本格')
            elif compact:
                row.update(body=PRESENT,covered=True,reason='主体居中且覆盖本格，允许外伸')
            elif centered:
                row['reason']='目标有覆盖，外伸或形状不足以确认独立到位'
        old=(previous or {}).get(name,{})
        revisit=(cohort is not None and name not in cohort and old.get('step_ready',False) and old.get('b')==b and
                 old.get('c')==c and old.get('reference_revision')==row['reference_revision'])
        if c is None and revisit and row['body']==PRESENT and old.get('body')==PRESENT:
            row['deferred']=name not in renew
        if c is None or c in excluded or not 1<=c<=400:continue
        cx0,cy0=origin(c); dx,dy=(cx0-x)//P,(cy0-y)//P
        if abs(dx)+abs(dy)!=1 or votes<.22*P**2 or hints.get(b)==CLEAR:continue
        # The same body must intersect B centrally and lie in its B-to-C corridor.
        along=(cx-x-P/2)*dx+(cy-y-P/2)*dy
        side=abs((cy-y-P/2)*dx-(cx-x-P/2)*dy)
        if not (-P/2<=along<P and side<P/2 and max(w,h)<2.5*P
                and min(w,h)<2*P and (tile[P//4:3*P//4,P//4:3*P//4]==k).mean()>=.5):continue
        # B can be covered by the moving front/body even before the centroid
        # settles on B. Use the existing site coverage floors, not eta_B >= 2/3.
        if hints.get(b) in (PRESENT,SPANNING) or hints.get(c) in (PRESENT,SPANNING):
            row['covered']=True
        bounds=copper.bounds(c) if copper is not None else None
        if bounds is None:continue
        l,t,outer,inner=bounds
        next_tile=labels[cy0:cy0+P,cx0:cx0+P]
        row['exclusive_front']=bool((next_tile==k).any() and not ((next_tile!=0)&(next_tile!=k)).any())
        body=labels[t:t+2*P,l:l+2*P]==k
        yy,xx=np.ogrid[t:t+2*P,l:l+2*P]
        front=((xx-cx)*dx+(yy-cy)*dy>=0)
        # Verify the actual 2x2 patch on the NEW mask. On ordinary guard visits
        # keep the old clock; when due, this is a new independent observation.
        witness=old.get('witness') if revisit and old.get('contact')==HIT else None
        if witness is not None and row['covered']:
            v,u=witness
            sl=np.s_[v-1:v+1,u-1:u+1]
            if body[sl].all() and front[sl].all() and inner[sl].all():
                row.update(contact=HIT,deferred=name not in renew,witness=witness)
                continue
        overlap=(body & front & (inner!=0)).astype('uint8')
        patch=cv2.erode(overlap,np.ones((2,2),np.uint8),borderType=cv2.BORDER_CONSTANT,borderValue=0)
        row['contact'] = HIT if patch.any() else EDGE if (body & (outer!=0)).any() else MISS
        if row['contact']==HIT:
            yx=np.argwhere(patch)
            row['witness']=tuple(map(int,yx[len(yx)//2]))
    for names in claims.values():
        if len(names)>1:
            for n in names:
                r=result[n];r.update(body=UNKNOWN,covered=False,deferred=False,contact=NA if r['c'] is None else UNKNOWN,reason='同一主体覆盖多个任务目标')
    return result


class _Streak:
    def __init__(self):
        self.count=0
        self.first=self.last=self.frame=None

    def update(self,positive,full,frame,ns):
        if not positive or (self.count and ns-self.last>AGE_NS):
            self.count=0
        if positive and full:
            if not self.count:self.first=ns
            self.count+=1
            self.last,self.frame=ns,frame

    def fresh(self,now):
        return self.count>0 and 0<=now-self.last<=AGE_NS

    def ready(self,now):
        return self.fresh(now) and self.count>=5 and self.last-self.first>=250_000_000


class PhaseReview:
    def __init__(self):
        self.reset()

    def reset(self):
        self.key=self.last=None
        self.return_lag=0
        self.tracks={}

    def add(self, ctx, domain, frame, ns, now, after, rows):
        key=(ctx,domain,after,frozenset((n,r['b'],r['c'],r['reference_revision']) for n,r in rows.items()))
        if key!=self.key:self.reset();self.key=key
        if not ctx or ns<=after or not 0<=now-ns<=AGE_NS:
            self.reset();return
        if self.last:
            f,t=self.last
            if (f,t)==(frame,ns):return
            if frame<=f or ns<=t:self.reset();return
            if frame!=f+1 or ns-t>AGE_NS:self.tracks.clear()
        self.last=(frame,ns)
        self.return_lag=now-ns
        for n,r in rows.items():
            if n not in self.tracks:
                self.tracks[n]=(_Streak(),_Streak(),_Streak(),{})
            body,contact,handoff,prior=self.tracks[n]
            full=not r.get('deferred',False)
            p,q=prior.get('centroid'),r['centroid']
            if p is not None and q is not None and max(abs(x-y) for x,y in zip(p,q))>P/4:
                body.count=0
            body.update(r['body']==PRESENT,full,frame,ns)
            contact.update(r['contact']==HIT,full,frame,ns)
            handoff.update(r['contact']==HIT and r['covered'],full,frame,ns)
            self.tracks[n]=(body,contact,handoff,r)

    def due(self, previous, ns):
        """Don't defer until the next frame if its predicted return would be too late."""
        if not self.last:return set(previous)
        lead=max(0,ns-self.last[1])+self.return_lag
        return {n for n,r in previous.items() if r['step_ready'] and
                r['evidence_age_ms']*1e6+lead>=AGE_NS}

    def states(self,ctx,domain,now):
        if not self.key or self.key[:2]!=(ctx,domain) or not self.last:return {}
        _,ns=self.last
        for body,contact,handoff,_ in self.tracks.values():
            for streak in (body,contact,handoff):
                if streak.count and now-streak.last>AGE_NS:
                    streak.count=0
        if not 0<=now-ns<=AGE_NS:return {}
        out={}
        for n,(body,contact,handoff,r) in self.tracks.items():
            gate=body if r['c'] is None else handoff
            fresh=gate.fresh(now)
            out[n]=dict(r,arrived=body.ready(now),contact_confirmed=None if r['c'] is None else contact.ready(now),
                        step_ready=gate.ready(now),valid_count=gate.count if fresh else 0,
                        body_ns=body.last if body.ready(now) else None,
                        body_frame=body.frame if body.ready(now) else None,
                        evidence_ns=gate.last if gate.ready(now) else None,
                        evidence_frame=gate.frame if fresh else None,
                        evidence_age_ms=(now-gate.last)/1e6 if fresh else None,
                        evidence_span_ms=(gate.last-gate.first)/1e6 if fresh else 0)
        return out
