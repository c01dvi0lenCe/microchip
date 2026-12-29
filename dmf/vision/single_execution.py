"""Fixed-path single-drop protocol state only. No transport, serial, or GUI output."""
from dataclasses import dataclass
from uuid import uuid4

from .single_transport import SingleStepSeries


@dataclass(frozen=True)
class Intent:
    token:str
    context:str
    changes:tuple
    source:tuple|None
    requested_ns:int


class FixedPath:
    def __init__(self,path,droplet,epoch,*,policy,timeout_ns):
        self.path=tuple(path);self.id=droplet;self.epoch=epoch;self.policy=policy
        if len(path)<2 or not droplet or timeout_ns<=0:raise ValueError("invalid single transport task")
        for j in range(len(path)-1):SingleStepSeries("validate",droplet,path[j:j+3],epoch,policy=policy)
        self.timeout=timeout_ns;self.index=0;self.state="idle";self.context=uuid4().hex
        self.pending=None;self.sequence=None;self.series=None;self.events=[];self.deadline=None
        self.last_time=None

    def tick(self,now):
        if self.last_time is not None and now<self.last_time:self.stop("clock_regressed",now)
        self.last_time=now
        if self.deadline is not None and now>=self.deadline and self.state in ("pending","observing"):
            self.stop("deadline",now)
        if self.series:self.series.tick(now)

    def stop(self,reason,now):
        if self.state in ("paused","complete"):return
        self.events.append(dict(kind="ProtectivePause",reason=reason,context=self.context,ns=now))
        self.pending=self.series=None;self.state="paused"

    def _request(self,i,now,frame):
        self.pending=Intent(uuid4().hex,self.context,((self.path[i],0),(self.path[i+1],1)),frame,now)
        self.sequence=None;self.state="pending";self.deadline=now+self.timeout
        self.events.append(dict(kind="SwitchRequested",intent=self.pending.token,context=self.context,
                                source=frame,changes=self.pending.changes,ns=now))
        return self.pending

    def start(self,now,*,baseline_ok):
        self.tick(now)
        if self.state=="idle" and baseline_ok:return self._request(0,now,None)

    def bind_sequence(self,intent,seq):
        if self.state!="pending" or intent!=self.pending or self.sequence is not None or type(seq)!=int or seq<1:
            return False
        self.sequence=seq;return True

    def acknowledge(self,intent,seq,stage,now):
        self.tick(now)
        if self.state!="pending" or intent!=self.pending or self.sequence is None or seq!=self.sequence:return False
        if stage=="QUEUED":return False
        if stage!="APPLIED":self.stop("transaction_failed",now);return False
        if intent.source is not None:self.index+=1
        self.events.append(dict(kind="APPLIED",intent=intent.token,context=self.context,sequence=seq,ns=now,source=intent.source))
        self.pending=None;self.context=uuid4().hex;self.ack_ns=now;self.deadline=now+self.timeout
        self.series=SingleStepSeries(self.context,self.id,self.path[self.index:self.index+3],self.epoch,policy=self.policy)
        self.state="observing";return True

    def observe(self,context,droplet,epoch,sdk,ns,now,sample,contact,possible,*,safe):
        self.tick(now)
        if self.state!="observing" or context!=self.context or ns<=self.ack_ns:return
        if (droplet,epoch)!=(self.id,self.epoch):
            self.series.invalidate();return
        r=self.series.observe(sdk,ns,now,sample,contact,possible,in_step=True,safe=bool(safe and possible is not None
            and possible and set(possible).issubset(self.series.route)),source=(context,droplet,epoch))
        if r["terminal_complete"]:
            self.events.append(dict(kind="TerminalArrival",context=context,sdk=sdk,ns=ns,used_ns=now))
            self.state="complete";return
        if r["switch_selected"]:return self._request(self.index+1,now,(epoch,sdk,ns))
