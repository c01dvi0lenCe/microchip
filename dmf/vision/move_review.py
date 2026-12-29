"""Per-task optical evidence for a bound one-cell move; never authorizes output."""
from collections import deque
import math
import time

import numpy as np

from .shadow_step import CoreGrid


class OpticalMoveReview:
    def __init__(self,corners,steps,state):
        self.grid=CoreGrid(corners)
        self.steps=dict(steps)
        if len(self.steps)!=len(steps) or len(set(self.steps.values()))!=len(steps):
            raise ValueError('each step needs its own source and target')
        for a,b in self.steps.items():
            if (not all(isinstance(i,int) and 1<=i<=400 for i in (a,b)) or
                    sum(abs(i-j) for i,j in zip(divmod(a-1,20),divmod(b-1,20)))!=1):
                raise ValueError('expected adjacent core cells')
        self.state=state;self.bound={};self.proposals={}
        self.windows={};self.baseline={};self.epoch=None;self.invalid=False

    def observe(self,view,states,field,*,clock=time.perf_counter_ns):
        if self.invalid or not view:return []
        p=view[0].packet;epoch,sdk=p.capture_key
        if (field is None or max(math.dist(a,b) for a,b in zip(field.corners,self.grid.corners))>.45*field.pitch
                or (self.epoch is not None and epoch!=self.epoch)):
            self.invalid=True;self.windows.clear();return []
        self.epoch=epoch
        ns=getattr(p.timing,'receive_perf_counter_ns',None)
        emitted=[]
        for r in view:
            k=r.region_id
            if k in self.proposals:continue
            if (r.packet is not p or not ns or not 0<=clock()-ns<=250_000_000 or
                    states.get(k)!='following' or not r.data_valid or len(r.components)!=1):
                self.windows.pop(k,None);continue
            cell=self.grid.cell(r.components[0]['centroid_px'])
            source=self.bound.get(k,cell)
            if source not in self.steps:continue
            v=self.grid.measure(r,source,self.state['eta_arr'])
            if k not in self.bound:
                if not v or v[0]!=source or source in self.bound.values():continue
                last=self.baseline.get(k)
                if last and last[0]==source and 0<ns-last[1]<=2_000_000_000:
                    self.bound[k]=source
                self.baseline[k]=(source,ns)
                continue
            if not v or v[0]!=self.steps[source] or v[1]!=0:
                self.windows.pop(k,None);continue
            q=self.windows.setdefault(k,deque(maxlen=128))
            if q and (sdk!=q[-1][0]+1 or not 0<ns-q[-1][1]<=180_000_000):q.clear()
            q.append((sdk,ns,v[2]))
            n=max(5,self.state['arrival_frames']);span=max(.25,self.state['arrival_duration_s'])*1e9
            while len(q)>n and ns-q[1][1]>=span:q.popleft()
            if len(q)<n or ns-q[0][1]<span:continue
            if np.linalg.norm(np.ptp([s[2] for s in q],axis=0))*3.2>self.state['arrival_max_centroid_span_mm']:continue
            end=clock()
            if end-ns>250_000_000:q.clear();continue
            proposal=dict(id=k,source=source,target=self.steps[source],epoch=epoch,
                          first_sdk=q[0][0],last_sdk=sdk,span_s=(ns-q[0][1])/1e9,age_ms=(end-ns)/1e6,
                          control_output=False,electrical_ack_evaluated=False)
            self.proposals[k]=proposal;emitted.append(proposal)
        return emitted
