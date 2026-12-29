"""Image-only hints for G4 scheduling. A quiet patch is not a detection."""
import cv2
import numpy as np


class MotionPriority:
    def __init__(self):
        self.key=None
        self.time=None
        self.references={}
        self.quiet_since={}
        self.until={}
        self.active=()
        self.selected=()
        self.overloaded=False
        self.turn=0
        self.served={}
        self.background=()

    def inspect(self,packet,tracks):
        epoch,sdk=packet.capture_key
        now=packet.timestamp_s
        if self.key is None or epoch!=self.key[0] or now<=self.time:
            self.__init__()
        recent=self.key is not None and 0<now-self.time<=.5
        adjacent=self.key==(epoch,sdk-1) and 0<now-self.time<=.25
        self.key=(epoch,sdk);self.time=now
        for rid in self.references.keys()-tracks.keys():
            del self.references[rid],self.quiet_since[rid]
            self.until.pop(rid,None);self.served.pop(rid,None)
        for rid,t in tracks.items():
            x,y,w,h=t.region.roi
            patch=cv2.resize(packet.image_bgr[y:y+h,x:x+w],(32,32),interpolation=cv2.INTER_AREA)
            patch=cv2.cvtColor(patch,cv2.COLOR_BGR2GRAY).astype(np.int16)
            prev=self.references.get(rid)
            if not adjacent:self.quiet_since[rid]=now
            if not recent or prev is None or prev[0]!=t.region.roi:
                self.quiet_since[rid]=now
                self.references[rid]=(t.region.roi,patch)
                continue
            delta=patch-prev[1]
            # Subtract a common illumination offset; compare against an anchored
            # patch, not just the preceding frame, so slow displacements accumulate.
            if np.count_nonzero(np.abs(delta-np.median(delta))>12)>=32:
                self.until[rid]=now+1.5
                self.quiet_since[rid]=now
                self.references[rid]=(t.region.roi,patch)
        self.active=tuple(k for k in tracks if self.until.get(k,-1)>=now)

    def select(self,tracks,max_regions,budget,preferred=()):
        ids=tuple(tracks)
        if preferred:self.active=tuple(dict.fromkeys([i for i in preferred if i in tracks]+list(self.active)))
        self.overloaded=len(self.active)>budget and len(ids)>max_regions
        hot=() if self.overloaded else self.active
        if len(ids)<=max_regions:
            self.selected=tuple(hot)+tuple(i for i in ids if i not in hot)
        else:
            passive=[i for i in ids if i not in hot]
            slots=min(max_regions-len(hot),max(2,budget-len(hot)))
            keep=[i for i in self.background if i in passive][:slots] if self.turn%2 else []
            others=sorted((i for i in passive if i not in keep),key=lambda i:self.served.get(i,-1))
            self.background=tuple((keep+others)[:slots])
            self.selected=tuple(hot)+self.background
            self.served.update((i,self.turn) for i in self.background)
        self.turn+=1
        return self.selected
