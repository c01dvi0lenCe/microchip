"""One single-droplet switch rehearsal. In-memory transport only; no device option."""
import argparse
import json
from dataclasses import asdict
from pathlib import Path

from controllers.electrode_transaction import ElectrodeTransactionClient
from dmf.vision.shadow_barrier import Contact, Evidence, Frame, ShadowBarrier, Step


class OneSwitchBench:
    """Bound to one authoritative barrier instance, never consumes a saved GUI label."""
    def __init__(self, gate, *, lost_ack=False):
        if len(gate.step.routes)!=1 or gate.step.waiting:
            raise ValueError("single droplet only")
        self.gate=gate
        self.state="holding";self.event_id=None;self.lines=[];self.events=[]
        self._seq=None;self.result=None;self.lost_ack=lost_ack
        self.client=ElectrodeTransactionClient(self._memory_wire,initial_sequence=1,
            ack_timeout_s=.005,event_observer=self.events.append)

    def _memory_wire(self,line):
        self.lines.append(line)
        op,*args=line.split(":")
        if op=="BEGIN":
            self._seq=args[0];self.client.feed_line(f"ACK:{self._seq}:BEGIN")
        elif op=="SET":self.client.feed_line(f"ACK:{self._seq}:SET:{args[0]}")
        elif op=="COMMIT":
            self.client.feed_line(f"ACK:{self._seq}:QUEUED")
            if not self.lost_ack:
                self.client.feed_line(f"ACK:{self._seq}:APPLIED")
                self.client.feed_line(f"ACK:{self._seq}:APPLIED")
        else:raise AssertionError("unexpected operation")
        return True

    def poll(self,now):
        if self.state!="holding":return
        self.gate.tick(now_ns=now)
        if self.gate.paused:
            self.state="protective_pause";return
        if not self.gate.ready:return
        ready=next(e for e in reversed(self.gate.events) if e.kind=="GroupReady")
        _,(_,b,c)=self.gate.step.routes[0]
        self.state="pending";self.event_id=ready.event_id
        try:
            self.result=self.client.apply_changes({b:0,c:1})
        finally:
            self.state="one_applied_then_stop" if self.result and self.result.applied else "protective_pause"


def run(case):
    # Synthetic contact labels exercise transaction consumption, not G4 accuracy.
    step=Step("fixture-"+case,1,"test-map","test-rule",(("D1",(41,42,43)),),frozenset())
    gate=ShadowBarrier(step,start_ns=0,timeout_ns=3_000_000_000)
    bench=OneSwitchBench(gate,lost_ack=case=="missing_ack")
    for i in range(1,6):
        ns=i*125_000_000
        contact=Contact.UNCERTAIN if case=="uncertain" else Contact.SUFFICIENT
        d=Evidence("D1",contact,frozenset({41,42,43}),frozenset({41,42,43}),True,step,i,ns)
        gate.observe(Frame(step,i,ns,(d,),frozenset(),True,True),now_ns=ns+1)
        if i<5:bench.poll(ns+2)
    if case=="retracted":
        ns+=125_000_000
        d=Evidence("D1",Contact.NONE,frozenset({41,42}),frozenset({41,42,43}),True,step,6,ns)
        gate.observe(Frame(step,6,ns,(d,),frozenset(),True,True),now_ns=ns+1)
    if case=="expired":ns+=251_000_000
    bench.poll(ns+2);bench.poll(ns+3)
    if bench.state=="holding":bench.poll(3_000_000_000)
    return dict(case=case,status=bench.state,context=step.context,consumed=bench.event_id,
                visual_events=[asdict(e) for e in gate.events],protocol=bench.lines,receipts=bench.events,
                result=asdict(bench.result) if bench.result else None,source_released=False,
                physical_transport_result=None,control_output=False,transport="in_memory")


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--output",type=Path)
    args=p.parse_args()
    report=[run(c) for c in ("confirmed","uncertain","retracted","expired","missing_ack")]
    if args.output:
        with args.output.open("x",encoding="utf8") as f:json.dump(report,f,indent=2)
    else:print(json.dumps(report,indent=2))


if __name__=="__main__":
    main()
