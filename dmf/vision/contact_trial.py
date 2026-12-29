"""Single reservation-step event recorder. No serial, actuator or planning side effects."""
from collections import deque
from pathlib import Path
import threading
import time

import cv2
import numpy as np

from .contact_geometry import ContactGeometry, clearance, component_pixels, validate_routes
from .shadow_step import CoreGrid


class ContactReceipts:
    def __init__(self,routes):
        self.routes=routes;self.cells={i for r in routes for i in r}
        self.state={};self.pending=set();self.acks={};self.revision=0;self.breaks=0
        self.lock=threading.Lock()

    def emit(self,e):
        kind=e['event'];req=e.get('request_id')
        with self.lock:
            if kind=='initial_state':
                self.state=({i:i in e['active_ids'] for i in self.cells} if e['state_known'] else
                            {int(i):bool(v) for i,v in e.get('confirmed_subset',{}).items()})
                self.pending=set(e['pending_request_ids']);self.acks.clear()
            elif kind in ('transaction_requested','all_off_requested'):self.pending.add(req)
            elif kind=='applied':
                changes={int(i):bool(v) for i,v in e['changes'].items()}
                if req not in self.pending or not changes.keys()<=self.cells:self.breaks+=1
                self.pending.discard(req);self.state.update(changes)
                for a,b,c in self.routes:
                    if not changes.keys().isdisjoint((a,b,c)):
                        if (a in self.acks or c in changes):self.breaks+=1
                        if (self.state.get(a),self.state.get(b),self.state.get(c))==(False,True,False):
                            self.acks[a]=(e['sequence'],e['host_perf_counter_ns'])
            elif kind in ('state_unknown','transaction_failed','all_off_failed','all_off_confirmed'):
                self.breaks+=1;self.state.clear();self.acks.clear();self.pending.discard(req)
            else:return
            self.revision+=1

    def snapshot(self):
        with self.lock:
            return self.revision,self.breaks,bool(self.pending),dict(self.state),dict(self.acks)


def patch(image,xy,pitch):
    x,y=map(round,xy);r=max(4,round(.62*pitch))
    sample=image[y-r:y+r+1,x-r:x+r+1]
    if sample.shape[:2]!=(2*r+1,2*r+1):return None
    return cv2.resize(cv2.cvtColor(sample,cv2.COLOR_BGR2GRAY),(24,24),interpolation=cv2.INTER_AREA)


class ContactTrial:
    def __init__(self,field,routes,count,reference,*,scope='live',video=None):
        self.routes=tuple(tuple(r) for r in routes);validate_routes(self.routes)
        if not len(routes)<=count<=32:raise ValueError('场内滴数须包含移动滴且不超过 32')
        self.field=field;self.grid=CoreGrid(field.corners);self.count=count
        self.reference_capture=None
        self.geometry={a:ContactGeometry(self.grid,field.pitch,(a,b,c),reference,self.routes)
                       for a,b,c in self.routes}
        self.receipts=ContactReceipts(self.routes);self.scope=scope;self.video=video
        self.events=[];self.seen=set();self.baseline={};self.bound={};self.held={}
        self.windows={};self.passed=set();self.epoch=None;self.breaks=None
        self.ready_ns=None;self.invalid=False;self.status='等待源开、B/C 关及全场身份基线'
        self.lock=threading.RLock();self.closed=False

    def fail(self,message):
        self.invalid=True;self.status=message;self.windows.clear()

    @property
    def priority_ids(self):
        return tuple(self.bound.values()) if not (self.invalid or self.closed or self.completed) else ()

    @property
    def completed(self):
        return ('group_would_advance','group') in self.seen

    def close(self):
        with self.lock:
            self.closed=True
            return dict(scope=self.scope,routes=self.routes,scene_count=self.count,status=self.status,
                        bound=self.bound,events=list(self.events),control_output=False,
                        reference_capture=self.reference_capture,corners=self.field.corners,
                        baseline_capture_ns=self.ready_ns,
                        copper_levels={k:g.levels for k,g in self.geometry.items()})

    def observe(self,view,states,field,roster,*,clock=time.perf_counter_ns):
        with self.lock:
            if self.closed or self.invalid or self.completed or not view:return []
            before=len(self.events)
            self._observe(view,states,field,set(roster),clock)
            return self.events[before:]

    def _observe(self,view,states,field,roster,clock):
        p=view[0].packet;epoch,sdk=p.capture_key;ns=p.timing.receive_perf_counter_ns
        if self.video and (not p.timing.recording_path or Path(p.timing.recording_path)!=Path(self.video)):return
        if field is not self.field or self.epoch not in (None,epoch):
            self.fail('装夹定位或采集批次改变');return
        self.epoch=epoch
        rev,breaks,pending,volt,acks=self.receipts.snapshot()
        if self.ready_ns is not None and (self.breaks!=breaks or roster!=set(self.baseline)):
            self.fail('电极事务或液滴编号集合变化，本步停止记录');return
        if (pending or not ns or not 0<=clock()-ns<=250_000_000 or len(roster)!=self.count or
                any(r.packet is not p for r in view)):
            self.windows.clear();return
        visible={r.region_id:r for r in view if states.get(r.region_id)=='following'
                 and r.data_valid and len(r.components)==1}
        if self.ready_ns is None:
            if any((volt.get(a),volt.get(b),volt.get(c))!=(True,False,False) for a,b,c in self.routes):
                self.baseline.clear();return
            for k,r in visible.items():
                xy=r.components[0]['centroid_px'];cell=self.grid.cell(xy)
                if cell is None:continue
                old=self.baseline.get(k)
                self.baseline[k]=(cell,xy,ns,bool(old and old[0]==cell and 0<ns-old[2]<=3_000_000_000))
            if (roster!=set(self.baseline) or not all(v[3] and ns-v[2]<=3_000_000_000 for v in self.baseline.values())
                    or len({v[0] for v in self.baseline.values()})!=self.count):return
            ids={v[0]:k for k,v in self.baseline.items()}
            if any(a not in ids or b in ids or c in ids for a,b,c in self.routes):return
            bound={a:ids[a] for a,_,_ in self.routes}
            held={}
            for k,(cell,xy,*_) in self.baseline.items():
                if k in bound.values():continue
                if any(clearance(cell,i)<=1 for route in self.routes for i in route):
                    self.status='保持滴在本步安全邻域内，不能锁定本组';return
                sample=patch(p.image_bgr,xy,field.pitch)
                if sample is None or sample.std()<3:return
                held[k]=(xy,sample)
            if self.receipts.snapshot()[0]!=rev or not 0<=clock()-ns<=250_000_000:return
            self.bound=bound;self.held=held;self.ready_ns=ns;self.breaks=breaks
            self.status='C 基线已锁定，等待本步电极回执';return

        candidates={};valid_now=set()
        for a,b,c in self.routes:
            k=self.bound[a];r=visible.get(k);receipt=acks.get(a)
            if (not receipt or receipt[0] is None or not self.ready_ns<receipt[1]<ns or
                    (volt.get(a),volt.get(b),volt.get(c))!=(False,True,False) or not r):
                self.windows.pop(k,None);continue
            comp=component_pixels(r)
            value=None if comp is None else self.geometry[a].measure(p.image_bgr,*comp)
            if value is None:
                self.windows.pop(k,None);continue
            on_b,outer,nominal,inner=value
            if on_b:self.passed.add(k)
            if not nominal or k not in self.passed:
                self.windows.pop(k,None);continue
            q=self.windows.setdefault(k,deque(maxlen=128))
            if q and (sdk!=q[-1][0]+1 or not 0<ns-q[-1][1]<=180_000_000):q.clear()
            q.append((sdk,ns))
            while len(q)>5 and ns-q[1][1]>=250_000_000:q.popleft()
            candidates[k]=dict(id=k,route=[a,b,c],ack_sequence=receipt[0],ack_ns=receipt[1],
                               nominal_px=nominal,inner_px=inner,outer_px=outer)
            if len(q)>=5 and ns-q[0][1]>=250_000_000:valid_now.add(k)
        # Recheck the measured stationary patches on this same raw frame. A quiet
        # patch is a veto check, not a replacement for the original named baseline.
        guards_ok=len(valid_now)==len(self.routes)
        if guards_ok:
            for k,(xy,base) in self.held.items():
                cur=patch(p.image_bgr,xy,field.pitch)
                if (cur is None or (k in states and k not in visible) or
                        (k in visible and self.grid.cell(visible[k].components[0]['centroid_px'])!=self.baseline[k][0]) or
                        cv2.matchTemplate(cur,base,cv2.TM_CCOEFF_NORMED).item()<.94):
                    guards_ok=False;break
        done=clock()
        if not 0<=done-ns<=250_000_000 or self.receipts.snapshot()[0]!=rev:
            self.windows.clear();return
        def emit(kind,k,**detail):
            if (kind,k) in self.seen:return
            self.seen.add((kind,k))
            self.events.append(dict(event=kind,capture_epoch=epoch,sdk=sdk,capture_ns=ns,
                                    decision_ns=done,age_ms=(done-ns)/1e6,control_output=False,**detail))
        for k,d in candidates.items():
            emit('first_contact',k,**d)
            if k in valid_now:
                q=self.windows[k];emit('continuous_confirmation',k,**d,first_sdk=q[0][0],first_capture_ns=q[0][1])
        if guards_ok:
            emit('group_would_advance','group',ids=sorted(valid_now),
                 ack_sequences={k:d['ack_sequence'] for k,d in candidates.items()},
                 boundary_sensitive_ids=[k for k,d in candidates.items() if not d['inner_px']],
                 first_sdk=min(self.windows[k][0][0] for k in valid_now))
            self.status='已记录整组可推进（只读）'
        elif ('group_would_advance','group') not in self.seen:
            self.status=f'C 连续确认 {len(valid_now)}/{len(self.routes)}，整组等待'
