"""Re-read original pixels and saved native G4 masks. Never issues a calibration or an arrival."""
import argparse
from collections import Counter
import csv
import json
import hashlib
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from dmf.vision.auto_move import locate_field
from dmf.vision.contact_geometry import ContactGeometry, component_pixels, copper_bounds
from dmf.vision.design_registration import file_hash, load_design_map, project
from dmf.vision.image_io import read_image, write_image
from dmf.vision.shadow_step import CoreGrid


def rows(path):
    with path.open(encoding="utf-8-sig",newline="") as fp:return list(csv.DictReader(fp))


def candidate_fit(ref,field,design):
    grid=CoreGrid(field.corners); fit=[]; check=[]
    # Disjoint, distributed fit/check electrodes, all before the manual command.
    for row in range(1,20,3):
        for col in range(1,20,3):
            k=row*20+col+1;xy=grid.polygon(k).mean(axis=0).round().astype(int)
            rad=round(.8*field.pitch);x,y=xy-rad
            try:_,island,_,_=copper_bounds(ref[y:y+2*rad+1,x:x+2*rad+1],(rad,rad),field.pitch)
            except ValueError:continue
            v,u=np.nonzero(island)
            sample=dict(id=k,mm=design[k]["center_map_mm"],px=[x+u.mean(),y+v.mean()])
            (check if (row//3+col//3)%3==0 else fit).append(sample)
    if len(fit)<8 or len(check)<4:raise ValueError("insufficient fit/check islands")
    H,_=cv2.findHomography(np.float64([p["mm"] for p in fit]),np.float64([p["px"] for p in fit]),0)
    if H is None:raise ValueError("singular fit")
    for p in fit+check:p["residual_px"]=float(np.linalg.norm(np.asarray(project([p["mm"]],H))[0]-p["px"]))
    return H,fit,check


def run(video,archive,design_path,photos,out):
    out.mkdir(parents=True,exist_ok=False)
    trial=json.loads((archive/"report.json").read_text(encoding="utf8"))
    if Path(trial["video"]).resolve()!=video.resolve() or len(trial["routes"])!=1:raise ValueError("wrong trial")
    route=trial["routes"][0];rid=trial["bound"][str(route[0])]
    start=trial["reference_avi"];end=trial["last_avi"]
    ts=rows(video.with_suffix(".timestamps.csv"))
    lookup={int(r["video_frame_index"]):(int(r["capture_epoch"]),int(r["sdk_frame_number"]),
                int(r["host_receive_perf_counter_ns"])) for r in ts}
    directory=archive/"tracker"; obs={};regions={}
    for r in rows(directory/"events.csv"):
        if r["event"]=="move_observation":
            d=json.loads(r["detail"]);obs[d["epoch"],int(r["capture_identity"]),d["ns"]]=d
    for r in rows(directory/"regions.csv"):
        if r["region_id"]==rid:
            key=tuple(int(r[n]) for n in ("capture_epoch","capture_identity","host_receive_perf_counter_ns"))
            if key in regions:raise ValueError("ambiguous journal frame")
            regions[key]=r
    design={e["control_id"]:e for e in load_design_map(design_path)["electrodes"]}
    cap=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG)
    result=[]; pictures={}; inventory=[]
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES,start)
        for i in range(start,end+1):
            ok,image=cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1:raise ValueError("AVI decode/index")
            if i==start:
                ref=image;field=locate_field(ref)
                if not field:raise ValueError("no chip on reference")
                write_image(out/"reference_from_original.png",ref)
                H,fit,check=candidate_fit(ref,field,design)
                polys=[np.rint(project(design[k]["polygon_map_mm"],H)).astype(np.int32) for k in route]
                old=ContactGeometry(CoreGrid(field.corners),field.pitch,route,ref,[route])
                lo=np.maximum(0,np.min(np.vstack(polys),axis=0)-round(.5*field.pitch))
                hi=np.minimum(ref.shape[1::-1],np.max(np.vstack(polys),axis=0)+round(.5*field.pitch)+1)
                for path in sorted(photos.rglob("*.png")):
                    ph=read_image(path,cv2.IMREAD_COLOR);f=locate_field(ph) if ph is not None else None
                    inventory.append(dict(path=str(path),sha256=file_hash(path),size=ph.shape[1::-1] if ph is not None else None,
                        max_corner_difference_to_video_px=float(np.max(np.linalg.norm(
                        np.asarray(f.corners)-field.corners,axis=1))) if f else None,
                        accepted_current_mount=False))
            k=lookup[i];r=regions.get(k);d=obs.get(k,{})
            rec=dict(avi=i,sdk=k[1],epoch=k[0],ns=k[2],id=rid,state=d.get("states",{}).get(rid),
                     formal="not_evaluable",reason="no_accepted_mount_or_validated_mask_error",candidate="unavailable")
            result.append(rec)
            if not r or r["data_valid"]!="True" or not r["mask_path"] or rec["state"]!="following":continue
            mask=read_image(directory/r["mask_path"],cv2.IMREAD_GRAYSCALE)
            if mask is None or hashlib.sha256(mask.tobytes()).hexdigest()!=r["mask_pixels_sha256"]:
                raise ValueError("mask provenance")
            parts=[v for v in json.loads(r["components"]) if v["centroid_px"]==d["centers"][rid]]
            comp=component_pixels(SimpleNamespace(mask=mask,roi=json.loads(r["roi"]),components=parts,data_valid=True))
            if comp is None:continue
            origin,body=comp; crop=image[lo[1]:hi[1],lo[0]:hi[0]].copy()
            colour=crop.copy()
            for poly in polys:cv2.polylines(colour,[poly-lo],True,(20,210,255),1)
            cs,_=cv2.findContours(body.astype("uint8"),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
            cv2.polylines(colour,[c+origin-lo for c in cs],True,(255,255,0),1)
            pix=np.zeros(body.shape,np.uint8)
            cv2.fillPoly(pix,[polys[-1]-origin],1)
            counts=old.measure(image,origin,body)
            if counts is None:continue
            on_b,outer,nom,inner=counts
            rec.update(approx_gerber_px=int(np.count_nonzero(body & pix)),on_b=on_b,outer=outer,nominal=nom,
                       inner=inner,candidate="outside_estimate" if not outer else "inside_candidate"
                       if on_b and inner else "boundary_sensitive")
            key=(rec["candidate"],) if i not in (230,235) else (str(i),)
            if key not in pictures:
                pair=np.hstack((crop,colour));name=f"avi_{i}_{rec['candidate']}.png"
                write_image(out/name,pair);pictures[key]=name
    finally:cap.release()
    with (out/"frames.csv").open("x",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for row in result for k in row)));w.writeheader();w.writerows(result)
    summary=dict(video=str(video),route=route,id=rid,source_report_sha256=file_hash(archive/"report.json"),
                 design_sha256=file_hash(design_path),reference_avi=start,last_avi=end,
                 reference_sha256=file_hash(out/"reference_from_original.png"),H_design_mm_to_video_px=H.tolist(),
                 fit=fit,automatic_withheld_checks=check,reference_photos=inventory,accepted_calibration=False,
                 candidate_counts=dict(Counter(r["candidate"] for r in result)),formal_contacts=0,
                 scope="approximate replay-only fit, automated centroid residuals are not independent manual tooth-edge accuracy",
                 control_output=False,pictures=list(pictures.values()))
    (out/"review.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf8")
    return summary


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("video","archive","design","photos","output"):p.add_argument(k,type=Path)
    a=p.parse_args();print(run(a.video,a.archive,a.design,a.photos,a.output)["candidate_counts"])
