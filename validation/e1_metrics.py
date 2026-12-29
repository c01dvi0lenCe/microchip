"""Summarize an E1 task journal or a paced full-field replay, without opening a device."""
import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np


def stats(seq):
    if not seq:return dict(n=0,p50=None,p95=None,p99=None)
    q=np.percentile(seq,[50,95,99])
    return dict(n=len(seq),mean=float(np.mean(seq)),p50=q[0],p95=q[1],p99=q[2])


def read_csv(path):
    with path.open(encoding="utf-8-sig",newline="") as f:return list(csv.DictReader(f))


def summarize(path):
    path=Path(path);stages=defaultdict(list);samples=defaultdict(set);ages=defaultdict(list)
    reasons=Counter(); stale=groups=0; record_paths=set()
    if (path/"observations.jsonl").is_file():
        meta=dict(scope="task journal, host receive clock",control_output=False)
        ticks=[];start=None;end=None
        with (path/"observations.jsonl").open(encoding="utf8") as f:
            for line in f:
                r=json.loads(line);kind=r["kind"]
                if kind=="start":start=r["start_ns"]
                if kind=="pause":end=r["now_ns"];reasons[r["reason"]]+=1
                if kind=="observation":
                    groups+=1;age=r["age_ms"];stale+=age>250;reasons[r["reason"]]+=1
                    stages["receive_to_barrier_ms"].append(age)
                    if r.get("barrier_end_ns"):stages["barrier_ms"].append((r["barrier_end_ns"]-r["used_ns"])/1e6)
                    if r.get("follow_ns") is not None:stages["optical_association_ms"].append(r["follow_ns"]/1e6)
                    stages["task_association_geometry_ms"].append((r["used_ns"]-r["group_received_ns"])/1e6)
                    ticks.append(r["receive_ns"])
                    if r.get("recording"):record_paths.add(r["recording"])
                    for d in r["rows"]:
                        k=d["id"];samples[k];ages[k].append(age)
                        if d["task_bound"] and 0<=age<=250:samples[k].add(r["receive_ns"])
                elif kind=="rejected_frame":
                    groups+=1;age=(r["used_ns"]-r["receive_ns"])/1e6;stale+=age>250;reasons[r["reason"]]+=1
                    stages["receive_to_rejection_ms"].append(age)
                elif kind=="tile":
                    for k,v in (r.get("timing") or {}).items():
                        if k.endswith("_ms") or k=="allocated_bytes" and v is not None:stages[k].append(v)
                    if r.get("clock_policy")=="live":
                        stages["receive_to_roi_job_ms"].append((r["job_ns"]-r["receive_ns"])/1e6)
                    stages["submit_to_roi_job_ms"].append((r["job_ns"]-r["submitted_ns"])/1e6)
                elif kind=="panel_update":stages["receive_to_panel_ms"].append(r["age_ms"])
                elif kind=="invalid":reasons[r["reason"]]+=1
        if start is None:raise ValueError("missing task start")
        end=max([start,end or start,*ticks])
    else:
        meta=json.loads((path/"report.json").read_text(encoding="utf8"))
        release=read_csv(path/"release.csv");start=int(release[0]["host_ns"]);end=int(release[-1]["host_ns"])
        for r in read_csv(path/"returns.csv"):
            if r["kind"]!="complete":continue
            age=float(r["age_ms"]);groups+=1;stale+=age>250;stages["receive_to_poll_ms"].append(age)
            for k in filter(None,r["ids"].split(",")):
                ages[k].append(age)
                if r["fresh"]=="True":samples[k].add(int(r["receive_ns"]))
        for r in read_csv(path/"worker"/"events.csv"):
            if r["event"]=="tile_profile":
                d=json.loads(r["detail"])
                for k,v in (d.get("timing") or {}).items():
                    if k.endswith("_ms") or k=="allocated_bytes" and v is not None:stages[k].append(v)
                stages["receive_to_roi_job_ms"].append((d["job_ns"]-d["receive_ns"])/1e6)
    span=(end-start)/1e9
    per={}
    for k in sorted(samples):
        obs=sorted(samples[k])
        per[k]=dict(timely_named=len(obs),effective_hz=len(obs)/span if span>0 else None,
                    max_blind_ms=max(np.diff([start,*obs,end]))/1e6,
                    max_internal_gap_ms=max(np.diff(obs))/1e6 if len(obs)>1 else None,age_ms=stats(ages[k]))
    continuity={}
    for video in record_paths:
        side=Path(video).with_suffix(".recording.json")
        if side.is_file():
            c=json.loads(side.read_text(encoding="utf8"))["continuity"]
            continuity[video]=dict(sdk_missing=c.get("sdk_missing_between_received"),local_drops=c.get("local_dropped_frames"))
    return dict(scope=meta["scope"],span_s=span,groups=groups,expired=stale,expired_fraction=stale/groups if groups else None,
                stages={k:stats(v) for k,v in stages.items()},per_id=per,reasons=dict(reasons),
                recordings=sorted(record_paths),whole_recording_continuity=continuity,control_output=False)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("directories",type=Path,nargs="+");p.add_argument("--output",type=Path)
    a=p.parse_args();report={str(d):summarize(d) for d in a.directories}
    if a.output:
        with a.output.open("x",encoding="utf8") as f:json.dump(report,f,indent=2,ensure_ascii=False)
    else:print(json.dumps(report,indent=2,ensure_ascii=False))
