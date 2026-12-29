"""Raw-only visual review sheets, then compare locked labels against a saved B replay."""
import argparse
import csv
import hashlib
import json
from pathlib import Path


def records(p):
    with p.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def read(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def digest(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        while data := f.read(8 * 1024**2):
            h.update(data)
    return h.hexdigest()


def write_csv(p, rows):
    with p.open("x", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def sheets(replay, design, out):
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw

    s = read(replay / "summary.json")
    video = Path(s["video"])
    if digest(video) != s["video_sha256"] or digest(design) != s["design_sha256"]:
        raise ValueError("Source or geometry hash mismatch")
    ts = records(video.with_suffix(".timestamps.csv"))
    ids = [i for i,r in enumerate(ts) if s["B_requested_ns"]-2_000_000_000 <=
           int(r["host_receive_perf_counter_ns"]) < s["next_manual_request_ns"]]
    assert len(ids) == s["frames"] and all(i==int(ts[i]["video_frame_index"]) for i in ids)
    els = {e["control_id"]: e for e in read(design)["electrodes"]}
    H = np.array(s["H_design_to_px"])
    def px(points):
        return cv2.perspectiveTransform(np.float64([points]), H)[0]
    a,b,_ = s["route"]
    ac,bc = px([els[a]["center_map_mm"],els[b]["center_map_mm"]])
    width = int(np.ceil(2.9*np.linalg.norm(ac-bc)))
    x,y = np.floor(bc-width/2).astype(int)
    outline = np.int32(np.rint(px(els[b]["polygon_map_mm"])-[x,y])).reshape(-1,1,2)
    out.mkdir(parents=True,exist_ok=False)
    raw = out/"raw";raw.mkdir()
    cap = cv2.VideoCapture(str(video))
    thumbs = []
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES, ids[0])
        for i in ids:
            ok, im = cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES)) != i+1:
                raise ValueError(f"Cannot identify source frame {i}")
            crop = im[y:y+width,x:x+width].copy()
            assert crop.shape[:2] == (width,width)
            cv2.imencode(".png",crop)[1].tofile(str(raw/f"{i:04}.png"))
            if i == ids[0]:
                loc=crop.copy()
                cv2.polylines(loc,[outline],True,(0,230,255),2)
                cv2.imencode(".png",loc)[1].tofile(str(out/"locator_B_only.png"))
            thumbs.append(Image.fromarray(cv2.cvtColor(crop,cv2.COLOR_BGR2RGB)).resize((144,144)))
    finally:
        cap.release()
    for start in range(0,len(ids),24):
        batch=thumbs[start:start+24]
        page=Image.new("RGB",(6*148,((len(batch)+5)//6)*165),"white")
        draw=ImageDraw.Draw(page)
        for j,im in enumerate(batch):
            col,row=j%6,j//6
            draw.text((148*col+4,165*row+2),str(ids[start+j]),fill="black")
            page.paste(im,(148*col+2,165*row+17))
        page.save(out/f"sheet_{ids[start]:04}.jpg",quality=95)
    write_csv(out/"source_index.csv",[dict(avi=i,sdk=ts[i]["sdk_frame_number"],
        receive_ns=ts[i]["host_receive_perf_counter_ns"],after_B_ack=int(ts[i]["host_receive_perf_counter_ns"])>s["B_applied_ns"]) for i in ids])
    (out/"source.json").write_text(json.dumps(dict(avi=str(video),sha256=s["video_sha256"],
        bbox_xywh=[int(x),int(y),width,width],route=s["route"],map_sha256=s["design_sha256"],
        calibration_accepted=s["confirmed_registration"],navigation_only=s["navigation_only"]),indent=2,ensure_ascii=False),encoding="utf8")


def compare(replay, source_dir, labels, out):
    src=records(source_dir/"source_index.csv")
    rows=records(replay/"frames.csv")
    ref=read(labels)
    s=read(replay/"summary.json")
    raw_source=read(source_dir/"source.json")
    if (ref["video_sha256"]!=s["video_sha256"] or ref["route"]!=s["route"] or ref["seq"]!=s["seq"] or
        raw_source["sha256"]!=s["video_sha256"] or raw_source["route"]!=s["route"] or
        raw_source["map_sha256"]!=s["design_sha256"] or len(rows)!=len(src) or not rows):
        raise ValueError("Reference/replay mismatch")
    bounds=ref["ranges"]
    data=[]
    for raw,r in zip(src,rows):
        i=int(raw["avi"])
        if (any(raw[k]!=r[k] for k in ("avi","sdk","receive_ns")) or
            (raw["after_B_ack"]=="True") != (int(r["receive_ns"])>s["B_applied_ns"])):
            raise ValueError(f"Frame / clock mismatch: {i}")
        state,=[v for lo,hi,v in bounds if lo<=i<=hi]
        if state not in {"not_arrived","uncertain","arrived"}:raise ValueError(state)
        data.append(dict(avi=i,sdk=int(r["sdk"]),receive_ns=int(r["receive_ns"]),replay_used_ns=int(r["used_ns"]),
            after_B_ack=raw["after_B_ack"]=="True",review=state,valid=r["valid"]=="True",
            candidate=r["b_candidate"]=="True",confirmed=r["b_confirmed"]=="True",formal_state=r["formal_state"]))
    out.mkdir(parents=True,exist_ok=False)
    write_csv(out/"comparison.csv",data)
    step=[r for r in data if r["after_B_ack"]]
    yes=next((r for r in step if r["review"]=="arrived"),None)
    no=next((r for r in reversed(step) if (not yes or r["avi"]<yes["avi"]) and r["review"]=="not_arrived"),None)
    conf=next((r for r in step if r["confirmed"]),None)
    first=lambda key:next((r["avi"] for r in step if r[key]),None)
    summary=dict(review_sha256=digest(labels),post_ack_frames=len(step),
        last_definite_no_before_first_yes=no["avi"] if no else None,first_definite_yes=yes["avi"] if yes else None,
        first_candidate=first("candidate"),first_confirmation=first("confirmed"),
        first_confirmation_visual_state=conf["review"] if conf else None,
        confirmed_on_definite_no=sum(r["confirmed"] and r["review"]=="not_arrived" for r in step),
        confirmed_on_uncertain=sum(r["confirmed"] and r["review"]=="uncertain" for r in step),
        n_by_reference={v:sum(r["review"]==v for r in step) for v in ("not_arrived","uncertain","arrived")},
        source_frame_offset_from_first_yes_ms=(conf["receive_ns"]-yes["receive_ns"])/1e6 if conf and yes else None,
        replay_return_offset_from_first_yes_ms=(conf["replay_used_ns"]-yes["receive_ns"])/1e6 if conf and yes else None,
        missing_sdk_after_ack=sum(max(0,v["sdk"]-u["sdk"]-1) for u,v in zip(step,step[1:])),
        confirmed_signal_scope="saved offline developmental B rule; not live latency or electrical authorization")
    (out/"comparison.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf8")
    print(json.dumps(summary,ensure_ascii=False))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);subs=p.add_subparsers(dest="cmd",required=True)
    for name,keys in (("sheets",("replay","design","out")),("compare",("replay","source_dir","labels","out"))):
        sub=subs.add_parser(name)
        for k in keys:sub.add_argument(k,type=Path)
    args=vars(p.parse_args());fn=args.pop("cmd")
    (sheets if fn=="sheets" else compare)(**args)
