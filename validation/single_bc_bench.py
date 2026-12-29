"""Run the fixed-path decision core and production transaction client in memory."""
import argparse
from dataclasses import replace
import json
from pathlib import Path

from controllers.electrode_transaction import ElectrodeTransactionClient
from dmf.vision.shadow_barrier import Contact
from dmf.vision.single_execution import FixedPath
from dmf.vision.single_transport import SpatialSample


def exercise(policy,*,missing_ack=False):
    path=tuple(range(41,48));task=FixedPath(path,"unit-drop",1,policy=policy,timeout_ns=5_000_000_000)
    now=1;lines=[];transactions=[];intent=task.start(now,baseline_ok=True)
    def wire(line):
        lines.append(line);op,*args=line.split(":")
        if op=="BEGIN":rx(f"ACK:{args[0]}:BEGIN")
        if op=="SET":rx(f"ACK:{task.sequence}:SET:{args[0]}")
        if op=="COMMIT":
            rx(f"ACK:{args[0]}:QUEUED")
            if not missing_ack:
                rx(f"ACK:{args[0]}:APPLIED");rx(f"ACK:{args[0]}:APPLIED")
        return True
    def observer(e):
        transactions.append(e)
        if e["event"]=="transaction_requested":
            if not task.bind_sequence(intent,e["sequence"]):raise AssertionError("unbound request")
    client=ElectrodeTransactionClient(wire,event_observer=observer,initial_sequence=1,ack_timeout_s=.002)
    rx=client.feed_line
    source_sdk=0;rows=[]
    while intent:
        result=client.apply_changes(dict(intent.changes));now+=1
        task.acknowledge(intent,result.sequence,"APPLIED" if result.applied else "FAILED",now)
        if task.acknowledge(intent,result.sequence,"APPLIED",now):raise AssertionError("duplicate consumed")
        intent=None
        if task.state!="observing":break
        a,b,*c=task.series.route;sid=task.context
        for _ in range(5):
            source_sdk+=1;now+=125_000_000
            sample=SpatialSample(10.,10.,2.,2.,100,100,10,80,.8,.1,.8,.1,.95,True)
            contact=Contact.NONE
            if c and policy=="C":
                sample=replace(sample,in_b=False,eta_b=.5,on_b_px=50,rho_b=.5)
                contact=Contact.SUFFICIENT
            intent=task.observe(sid,task.id,1,source_sdk,now-1,now,sample,contact,{a,b},safe=True)
            if task.series.latest:rows.append(task.series.latest)
        if not intent:break
    return dict(policy=policy,task_state=task.state,protocol=lines,events=task.events,bench_observations=rows,
                client_events=transactions,scope="synthetic observations and in-memory protocol only",
                physical_transport_result=None,control_output=False)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("out",type=Path);a=p.parse_args()
    with a.out.open("x",encoding="utf8") as f:
        json.dump([exercise("B"),exercise("C"),exercise("B",missing_ack=True)],f,indent=2)
