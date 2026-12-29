"""Read-only manual one-cell trial. No actuator or serial dependency."""
import threading

import cv2
import numpy as np


class CoreGrid:
    def __init__(self,corners):
        self.corners=np.float32(corners)
        if (self.corners.shape!=(4,2) or not np.isfinite(self.corners).all() or
                not cv2.isContourConvex(self.corners) or cv2.contourArea(self.corners)<400):
            raise ValueError('芯片四角不能形成有效核心阵列')
        grid=np.float32([(0,0),(20,0),(20,20),(0,20)])
        self.forward=cv2.getPerspectiveTransform(self.corners,grid)
        self.inverse=cv2.getPerspectiveTransform(grid,self.corners)

    def coordinates(self,xy):
        return cv2.perspectiveTransform(np.float32([[xy]]),self.forward)[0,0]

    def cell(self,xy):
        x,y=np.floor(self.coordinates(xy)).astype(int)
        return int(y*20+x+1) if 0<=x<20 and 0<=y<20 else None

    def polygon(self,eid):
        y,x=divmod(eid-1,20)
        return cv2.perspectiveTransform(np.float32([[(x,y),(x+1,y),(x+1,y+1),(x,y+1)]]),
                                        self.inverse)[0]

    def measure(self,r,source,eta):
        if not r.data_valid or r.mask is None or len(r.components)!=1:return None
        part=r.components[0];xy=part['centroid_px'];cell=self.cell(xy)
        if cell is None:return None
        l,t,w,h=part['bbox_xywh'];x,y,rw,rh=r.roi
        if l<=x or t<=y or l+w>=x+rw or t+h>=y+rh:return None
        _,labels,stats,_=cv2.connectedComponentsWithStats(r.mask,connectivity=8)
        idx=part['component_id']
        if not 0<idx<len(stats) or stats[idx].tolist()!=[l-x,t-y,w,h,part['area_px']]:return None
        pixels=labels[t-y:t-y+h,l-x:l-x+w]==idx
        def fraction(eid):
            poly=np.rint(self.polygon(eid)-[l,t]).astype(np.int32)
            mask=cv2.fillConvexPoly(np.zeros((h,w),np.uint8),poly,1)
            return float(np.count_nonzero(pixels & (mask!=0))/part['area_px'])
        if fraction(cell)<eta:return None
        return cell,fraction(source),tuple(self.coordinates(xy).astype(float))


class StepReceipts:
    """Snapshot under lock; SDK timestamps here are *not* exposure timestamps."""
    def __init__(self,source,target):
        self.lock=threading.Lock();self.pair=(source,target);self.state={}
        self.pending=set();self.rev=0;self.breaks=0;self.ns=0;self.seq=None

    def emit(self,e):
        kind=e['event'];req=e.get('request_id')
        with self.lock:
            if kind=='initial_state':
                self.state=({i:i in e['active_ids'] for i in self.pair} if e['state_known'] else
                            {int(i):bool(v) for i,v in e.get('confirmed_subset',{}).items() if int(i) in self.pair})
                self.pending=set(e['pending_request_ids'])
            elif kind in ('transaction_requested','all_off_requested'):
                self.pending.add(req)
            elif kind=='applied':
                changes={int(i):bool(v) for i,v in e['changes'].items()}
                if changes.keys()-set(self.pair):self.breaks+=1
                self.state.update(changes);self.pending.discard(req)
            elif kind=='all_off_confirmed':
                self.state={i:False for i in self.pair};self.pending.discard(req);self.breaks+=1
            elif kind in ('state_unknown','transaction_failed','all_off_failed'):
                self.state.clear();self.pending.discard(req);self.breaks+=1
            else:return
            self.rev+=1;self.ns=e['host_perf_counter_ns'];self.seq=e.get('sequence')

    def snapshot(self):
        with self.lock:
            return (self.rev,self.breaks,bool(self.pending),*(self.state.get(i) for i in self.pair),
                    self.ns,self.seq)


class ShadowStep:
    def __init__(self,corners,source,target,count,thresholds):
        if (not all(type(i) is int and 1<=i<=400 for i in (source,target))
                or sum(abs(a-b) for a,b in zip(divmod(source-1,20),divmod(target-1,20)))!=1):
            raise ValueError('源与目标必须是核心阵列内上下或左右相邻的两个电极')
        if count not in (5,6):raise ValueError('本轮验收只接受 5 或 6 滴')
        self.grid=CoreGrid(corners);self.source=source;self.target=target;self.count=count
        self.thresholds=thresholds;self.receipts=StepReceipts(source,target)
        self.epoch=None;self.anchors=None;self.mover=None;self.previous=None;self.samples=[]
        self.baseline_ns=None;self.breaks=None;self.status='等待源格和其余液滴的基线'
        self.proposal=None;self.invalid=False

    def reset_window(self,status):
        self.samples.clear();self.previous=None;self.status=status

    def invalidate(self,status):
        self.invalid=True;self.reset_window(status)

    def measure(self,r):
        return self.grid.measure(r,self.source,self.thresholds['eta_arr'])

    def observe(self,group,states,fresh,now_ns):
        if self.invalid or self.proposal:return
        p=group[0].packet;epoch,sdk=p.capture_key;ns=p.timing.receive_perf_counter_ns
        if self.epoch is not None and epoch!=self.epoch:
            self.invalidate('采集批次变化，需重新验收');return
        self.epoch=epoch
        receipt=self.receipts.snapshot()
        rev,breaks,pending,src,tgt,ack_ns,seq=receipt
        if self.anchors is not None and breaks!=self.breaks:
            self.invalidate('出现无关电极操作或状态失效');return
        if not (fresh and ns and 0<=now_ns()-ns<=250_000_000 and all(
                r.packet is p and r.scene_complete for r in group) and len(group)==self.count and
                set(states)=={r.region_id for r in group} and all(s=='following' for s in states.values())):
            self.reset_window('等待完整、新鲜且身份明确的同帧观测');return
        values={r.region_id:self.measure(r) for r in group}
        if self.anchors is not None and (values.keys()!=self.anchors.keys() or
                any(v is not None and k!=self.mover and v[0]!=self.anchors[k] for k,v in values.items())):
            self.invalidate('编号集合变化或保持液滴已离开原格');return
        if pending or ack_ns>ns or (src,tgt)!=((True,False) if self.anchors is None else (False,True)):
            self.reset_window('等待手动源开目标关' if self.anchors is None else '基线已锁定，等待读回源关目标开');return
        if any(v is None for v in values.values()):
            self.reset_window('等待主体稳定进入电极');return
        cells={k:v[0] for k,v in values.items()}
        if self.anchors is None:
            good=len(set(cells.values()))==self.count and self.source in cells.values() and self.target not in cells.values()
        else:
            good=(seq is not None and ack_ns>self.baseline_ns and cells==dict(self.anchors,**{self.mover:self.target})
                  and values[self.mover][1]==0)
        done=now_ns()
        if not good or done-ns>250_000_000 or self.receipts.snapshot()!=receipt:
            self.reset_window('等待身份、目标占据、源格拖尾和邻滴同时满足');return
        signature=(rev,tuple(sorted(cells.items())))
        if not self.previous or (sdk-1,signature)!=self.previous[:2] or not 0<ns-self.previous[2]<=180_000_000:
            self.samples.clear()
        self.previous=(sdk,signature,ns)
        self.samples.append((ns,[values[k][2] for k in sorted(values)]))
        n=max(5,self.thresholds['arrival_frames'])
        span=max(.25,self.thresholds['arrival_duration_s'])*1e9
        while len(self.samples)>n and ns-self.samples[1][0]>=span:self.samples.pop(0)
        self.samples=self.samples[-max(64,n):]
        self.status=f'稳定观测 {len(self.samples)}/{n}'
        coords=np.asarray([v for _,v in self.samples])
        if (len(self.samples)<n or ns-self.samples[0][0]<span or
                np.linalg.norm(np.ptp(coords,axis=0),axis=1).max()*3.2>self.thresholds['arrival_max_centroid_span_mm']):return
        if self.anchors is None:
            self.anchors=cells;self.breaks=breaks;self.baseline_ns=ns
            self.mover=next(k for k,v in cells.items() if v==self.source)
            self.reset_window('基线已锁定，可手动走一格')
        else:
            done=now_ns()
            if done-ns>250_000_000 or self.receipts.snapshot()!=receipt:
                self.reset_window('结果延迟或电极状态变化');return
            self.proposal=dict(event='would_advance',mover=self.mover,source=self.source,target=self.target,
                anchors=self.anchors,baseline_ns=self.baseline_ns,ack_sequence=seq,ack_ns=ack_ns,
                capture_epoch=epoch,first_sdk=sdk-len(self.samples)+1,last_sdk=sdk,
                first_receive_ns=self.samples[0][0],last_receive_ns=ns,decision_ns=done,
                age_ms=(done-ns)/1e6,control_output=False)
            self.status='已记录拟推进，未切换电极'
