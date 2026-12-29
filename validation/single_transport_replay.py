"""Replay one logged manual transition; provisional geometry is NEVER live calibration."""
import argparse
import csv
import json
import math
import time
from pathlib import Path
from types import SimpleNamespace as NS

import cv2
import numpy as np

from dmf.vision.auto_move import bodies, locate_field
from dmf.vision.contact_geometry import component_pixels
from dmf.vision.design_registration import file_hash,load_design_map,project
from dmf.vision.e1_session import overlaps
from dmf.vision.image_io import write_image
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.registered_evidence import RegisteredFootprint
from dmf.vision.shadow_barrier import Contact
from dmf.vision.single_transport import SingleStepSeries, TransportGeometry
from dmf.vision.task_regions import TaskBinding
from dmf.vision.whole_chip_geometry import components,extract_tile,plan_tiles,stitch_core,Tile
from validation.e1_reference_replay import candidate_fit,rows


def dump_csv(path,data):
    with path.open("x",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=list(data[0]));w.writeheader();w.writerows(data)


def plot(out,data,events):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig,axes=plt.subplots(4,2,figsize=(11,10),layout="constrained")
    t=[r["t_s"] for r in data]
    for ax,(cols,title,units) in zip(axes.flat,[
        (("x_px","y_px"),"Centroid (full sensor)","px"),(("rho_b",),"Target electrode coverage","fraction"),
        (("eta_a","eta_b"),"Fraction of droplet on A / B","fraction"),(("d_b_mm",),"Distance to B","mm"),
        (("progress",),"Projected A-to-B progress","pitch fraction"),(("area_px",),"Projected droplet area","pixels"),
        (("c_front_px",),"Connected inner front on C","pixels"),
        (("b_candidate","b_confirmed","c_nominal_candidate","c_confirmed","switch_b","switch_c"),"Evidence timeline","event")]):
        if units=="event":
            labels=["B spatial","B confirmed","C nominal","C confirmed","Switch B","Switch C"]
            for j,col in enumerate(cols):
                ax.hlines(j,t[0],t[-1],color=".88",lw=.6)
                ax.scatter([r["t_s"] for r in data if r[col]],[j]*sum(bool(r[col]) for r in data),s=7)
            ax.set_yticks(range(len(cols)),labels);ax.invert_yaxis()
            ax.axvline(events["B_applied_s"],ls=":",lw=1,color=".4");ax.set(title=title,xlabel="Host receive time (s)")
            continue
        for col in cols:
            y=[np.nan if r[col] is None else float(r[col]) for r in data]
            if not np.isfinite(y).any():
                ax.text(.5,.5,"Not measurable in this geometry",transform=ax.transAxes,ha="center",color=".35")
                continue
            ax.plot(t,y,label=col,lw=1.2,marker=".",ms=3,drawstyle="steps-post" if units=="flag" else "default")
        ax.axvline(events["B_applied_s"],ls=":",lw=1,color=".4");ax.set(title=title,ylabel=units,xlabel="Host receive time (s)")
        if ax.get_legend_handles_labels()[1]:ax.legend(frameon=False,fontsize=8,ncol=2)
        ax.grid(axis="y",alpha=.15)
    fig.suptitle("Recorded single-droplet transport | exploratory registration, no output")
    for ext in ("png","pdf"):fig.savefig(out/("features."+ext),dpi=200)
    plt.close(fig)


def event_table(out,data,report):
    records=[]
    def add(kind,t,source=None,scope="replay hypothesis"):
        before=next((r for r in reversed(data) if r["receive_ns"]<=t),None)
        after=next((r for r in data if r["receive_ns"]>=t),None)
        records.append(dict(event=kind,scope=scope,time_ns=t,source_avi=source["avi"] if source else None,
            source_sdk=source["sdk"] if source else None,source_receive_ns=source["receive_ns"] if source else None,
            preceding_avi=before["avi"] if before else None,following_avi=after["avi"] if after else None))
    for name in ("B_requested_ns","B_applied_ns","next_manual_request_ns"):
        add(name,report[name],scope="original manual journal, not a visual command")
    for k in ("b_candidate","b_confirmed","c_nominal_candidate","c_confirmed","switch_b","switch_c"):
        old=False
        for r in data:
            flag=bool(r[k])
            if flag!=old:add(k if flag else k+"_withdrawn",r["used_ns"],r)
            old=flag
    dump_csv(out/"events.csv",sorted(records,key=lambda r:r["time_ns"]))


def review_saved(folder,destination):
    """Rebuild plots and event alignment only; never run inference or edit frame records."""
    data=rows(folder/"frames.csv")
    for r in data:
        for key in ("t_s","x_px","y_px","rho_b","eta_a","eta_b","area_px","d_b_mm","progress","c_front_px"):
            r[key]=float(r[key]) if r[key] else None
        for key in ("avi","sdk","receive_ns","used_ns"):r[key]=int(r[key])
        for key in ("b_candidate","b_confirmed","c_nominal_candidate","c_confirmed","switch_b","switch_c"):
            r[key]={"":None,"True":True,"False":False}[r[key]]
    report=json.loads((folder/"summary.json").read_text(encoding="utf8"))
    destination.mkdir(exist_ok=False);plot(destination,data,report);event_table(destination,data,report)


def run(video,design_path,out,route,seq,model,*,navigation_only=False):
    a,b,c=route;context=f"{video.stem}:ack{seq}"
    ts=rows(video.with_suffix(".timestamps.csv"));journal=rows(video.with_suffix(".electrodes.csv"))
    states=rows(video.with_suffix(".frame_electrodes.csv"))
    ack=next(r for r in journal if r["event"]=="applied" and int(r["sequence"])==seq)
    req=next(r for r in journal if r["event"]=="transaction_requested" and r["request_id"]==ack["request_id"])
    if json.loads(ack["changes"])!={str(a):0,str(b):1}:raise ValueError("route/ACK mismatch")
    stamp=lambda r:int(r["host_perf_counter_ns"])
    stop=min(stamp(r) for r in journal if r["event"]=="transaction_requested" and stamp(r)>stamp(ack))
    ids=[i for i,s in enumerate(ts) if stamp(req)-2e9<=int(s["host_receive_perf_counter_ns"])<stop]
    epochs={ts[i].get("capture_epoch") or "" for i in ids}
    if len(epochs)!=1:raise ValueError("recording epoch changed or no task frames")
    epoch_raw=epochs.pop();epoch=int(epoch_raw) if epoch_raw else 0
    series=SingleStepSeries(context,"task-1",route,epoch)
    out.mkdir(parents=True,exist_ok=False);(out/"masks").mkdir()
    model=NativeTileG4Predictor(model)
    cap=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
    electrodes={e["control_id"]:e for e in load_design_map(design_path)["electrodes"]}
    centers={i:e["center_map_mm"] for i,e in electrodes.items()}
    data=[];previous=None;baseline=False;last_good=None;lost=False
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES,ids[0])
        for i in ids:
            ok,image=cap.read();s=ts[i];e=states[i]
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1 or any(int(r["video_frame_index"])!=i for r in (s,e)):
                raise ValueError("AVI/source mismatch")
            ns=int(s["host_receive_perf_counter_ns"]);sdk=int(s["sdk_frame_number"])
            if int(e["host_receive_perf_counter_ns"])!=ns:raise ValueError("source/receipt clock mismatch")
            if i==ids[0]:
                t0=ns;field=locate_field(image)
                if not field:raise ValueError("cannot locate chip")
                if navigation_only:
                    H=cv2.getPerspectiveTransform(np.float32([(0,0),(64,0),(64,64),(0,64)]),np.float32(field.corners))
                    fit=[];checks=[]
                else:H,fit,checks=candidate_fit(image,field,electrodes)
                polys={k:project(v["polygon_map_mm"],H) for k,v in electrodes.items()}
                g=TransportGeometry(polys,image.shape[1::-1],np.linalg.inv(H),centers)
                radius=math.ceil(max(p["residual_px"] for p in checks)+math.sqrt(.5)) if checks else None
                foot=(RegisteredFootprint(TaskBinding(polys,image.shape[1::-1],context,"offline-estimate"),
                    capture_epoch=epoch,uncertainty_px=radius) if radius else None)
                pts=np.vstack([polys[k] for k in route]);lo=np.maximum(0,np.floor(pts.min(0)-field.pitch*.75)).astype(int)
                hi=np.minimum(image.shape[1::-1],np.ceil(pts.max(0)+field.pitch*.75)).astype(int)
                x,y=map(int,lo);w,h=map(int,hi-lo);roi=x,y,w,h
                tiles=plan_tiles(image.shape,roi)
            started=time.perf_counter_ns();mask=np.zeros((h,w),np.uint8)
            for tile in tiles:
                pred,=model.predict_batch([extract_tile(image,tile)])
                stitch_core(mask,pred,Tile(tile.core_x-x,tile.core_y-y,tile.core_w,tile.core_h))
            parts=[dict(v,centroid_px=(v["centroid_px"][0]+x,v["centroid_px"][1]+y),
                bbox_xywh=(v["bbox_xywh"][0]+x,v["bbox_xywh"][1]+y,*v["bbox_xywh"][2:])) for v in components(mask)]
            packet=NS(video_id=context,image_bgr=image,capture_key=(epoch,sdk))
            candidates=[]
            for p in bodies(parts,field,roi):
                obs=NS(region_id="task-1",roi=roi,components=[p],packet=packet,mask=mask,data_valid=True)
                body=component_pixels(obs)
                if body is None:continue
                if previous is None:
                    if ns>=stamp(req) or cv2.pointPolygonTest(np.float32(polys[a]),p["centroid_px"],False)<0:continue
                elif not overlaps(previous,body):continue
                candidates.append((obs,body))
            active=set(json.loads(e["confirmed_active_ids"] or "[]"))
            in_step=ns>stamp(ack) and e["state_status"]=="confirmed" and not {a,c}&active and b in active
            sample=px=None;nominal=None
            if len(candidates)==1 and not lost:
                obs,body=candidates[0]
                if previous is not None and last_good is not None and ns-last_good>series.rules.age_ns:
                    lost=True
                elif previous is not None or (a in active and not {b,c}&active and e["state_status"]=="confirmed"):
                    if previous is not None and ns<stamp(req):baseline=True
                    previous=body;last_good=ns
                    if baseline:
                        sample=g.measure(body[1],body[0],a,b)
                        nominal=bool(sample.on_b_px and g.measure(body[1],body[0],b,c).on_b_px)
                        px=foot.measure(obs,droplet="task-1",route=route,tracking_state="following") if foot else None
            elif previous is not None and len(candidates)>1:lost=True
            age=time.perf_counter_ns()-started
            classification=Contact.NONE if px and not px.c_outer else Contact.UNCERTAIN
            safety=bool(px and px.occupied and px.possible_occupancy.issubset(route))
            row=series.observe(sdk,ns,ns+age,sample,classification,px.possible_occupancy if px else None,
                in_step=in_step,safe=safety,why="" if sample else "identity_or_baseline_unknown")
            name=f"masks/{i:05d}.png";write_image(out/name,mask)
            row.update(avi=i,t_s=(ns-t0)/1e9,device_ticks=s["device_timestamp_raw"],roi=roi,mask=name,
                component_id=obs.components[0]["component_id"] if sample else None,
                c_nominal_candidate=nominal if row["valid"] else None,
                c_front_px=px.c_front_patch if px and row["valid"] else None,
                scope="exploratory_core_navigation_only" if navigation_only else "exploratory_same_video_H",
                formal_state="Unknown",formal_would_switch=False,applied=in_step,safety_ok=safety,
                occupied=sorted(px.occupied) if px and row["valid"] else None,
                possible=sorted(px.possible_occupancy) if px and row["valid"] else None,
                outside_corridor=sorted(px.possible_occupancy.difference(route)) if px and row["valid"] else None)
            data.append(row)
            if i in (ids[0],ids[-1]) or (row["b_candidate"] and not any(v["b_candidate"] for v in data[:-1])):
                crop=image[y:y+h,x:x+w].copy()
                for k in route:cv2.polylines(crop,[np.int32(np.rint(polys[k]-lo))],True,(0,190,255),1)
                contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
                cv2.drawContours(crop,contours,-1,(255,230,0),1)
                write_image(out/f"avi_{i:05d}.png",np.hstack((image[y:y+h,x:x+w],crop)))
    finally:cap.release()
    def first(key):
        r=next((r for r in data if r[key]),None)
        return {k:r[k] for k in ("avi","sdk","receive_ns","used_ns","t_s")} if r else None
    summary=dict(video=str(video),video_sha256=file_hash(video),weights=model.manifest["weights_sha256"],route=route,
        seq=seq,B_requested_ns=stamp(req),B_applied_ns=stamp(ack),B_applied_s=(stamp(ack)-t0)/1e9,
        next_manual_request_ns=stop,frames=len(data),valid=sum(v["valid"] for v in data),baseline=baseline,
        sdk_missing=sum(max(0,v["sdk"]-u["sdk"]-1) for u,v in zip(data,data[1:])),fit=fit,checks=checks,
        design_sha256=file_hash(design_path),H_design_to_px=H.tolist(),registration_only_radius_px=radius,
        confirmed_registration=False,c_rule_accepted=False,control_output=False,navigation_only=navigation_only,
        age_scope="measured offline processing, not historical live age",epoch_scope="original capture_epoch" if epoch_raw else "one original recording; no SDK epoch column",
        exploratory={k:first(k) for k in ("b_candidate","b_confirmed","c_nominal_candidate","c_confirmed","switch_b","switch_c")},
        formal_switch_b=None,formal_switch_c=None)
    dump_csv(out/"frames.csv",data)
    (out/"summary.json").write_text(json.dumps(summary,indent=2,ensure_ascii=False),encoding="utf8")
    plot(out,data,summary);event_table(out,data,summary);return summary


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("video","design","out"):p.add_argument(k,type=Path)
    p.add_argument("--route",nargs=3,type=int,required=True);p.add_argument("--seq",type=int,required=True)
    p.add_argument("--navigation-only",action="store_true",help="explicit coarse diagnostic; no geometry/switch permit")
    p.add_argument("--model",default="models/g4_unet");a=p.parse_args()
    print(run(a.video,a.design,a.out,a.route,a.seq,a.model,navigation_only=a.navigation_only)["exploratory"])
