"""Short-lived per-electrode evidence; no tracking IDs and no hardware access."""
from collections import deque
from .live_array_sites import AGE_NS, PRESENT


class PhaseSites:
    def __init__(self):
        self.reset()

    def reset(self):
        self.key=None
        self.last=None
        self.windows={}

    def add(self,context,domain,targets,frame,ns,now,after,observations,hints):
        key=(context,domain,frozenset(targets),after)
        if self.key!=key:
            self.reset();self.key=key
        if ns<=after or not 0<=now-ns<=AGE_NS:
            self.reset();return
        if self.last==(frame,ns):return
        if self.last:
            f,t=self.last
            if frame<=f or ns<=t:
                self.reset();return
            if frame!=f+1 or ns-t>AGE_NS:self.windows.clear()
        self.last=frame,ns
        for i in key[2]:
            if hints.get(i)!=PRESENT or (i in observations and observations[i]!=PRESENT):
                self.windows.pop(i,None);continue
            if i not in observations:continue  # not visited; never counts as a new hit
            w=self.windows.setdefault(i,deque(maxlen=256))
            if w and ns-w[-1][1]>AGE_NS:w.clear()
            w.append((frame,ns))
            while len(w)>5 and ns-w[1][1]>=250_000_000:w.popleft()

    def ready_sites(self,context,domain,now):
        if not self.key or self.key[:2]!=(context,domain):return set()
        return {i for i,w in self.windows.items() if len(w)>=5 and
                w[-1][1]-w[0][1]>=250_000_000 and 0<=now-w[-1][1]<=AGE_NS}
