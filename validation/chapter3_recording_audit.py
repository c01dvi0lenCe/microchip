"""Read-only timing audit for a finalized auto-move recording; no hardware imports."""
import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path

import numpy as np


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def key(row, sdk="sdk_frame_number"):
    return tuple(int(row[k]) for k in ("capture_epoch", sdk, "host_receive_perf_counter_ns"))


def stats(values):
    if not values:
        return dict(n=0, mean=None, p95=None, p99=None)
    a = np.asarray(values, dtype=float)
    if not np.all(np.isfinite(a)) or np.min(a) < 0:
        raise ValueError("negative or nonfinite elapsed time")
    return dict(n=len(a), mean=float(a.mean()), p95=float(np.percentile(a, 95)), p99=float(np.percentile(a, 99)))


def sample_clock(keys):
    if len(set(keys)) != len(keys) or len({k[0] for k in keys}) != 1 or len(keys) < 2:
        raise ValueError("need at least two unique deliveries in one capture epoch")
    if any(b[2] <= a[2] for a, b in zip(keys, keys[1:])):
        raise ValueError("nonmonotonic host capture clock")
    return (keys[-1][2]-keys[0][2])/1e9


def review_legacy_contacts(report, video, saved_indices):
    """A veto-only review; never turn milestone rows into per-frame evidence."""
    old = json.loads(report.read_text(encoding="utf-8"))
    if old.get("control_output") is not False or Path(old["video"]).resolve() != video.resolve():
        raise ValueError("not a read-only report from this recording")
    review = []
    for e in old["events"]:
        k = e["capture_epoch"], e["sdk"], e["capture_ns"]
        if k not in saved_indices or saved_indices[k] != e["avi_frame"]:
            raise ValueError("contact report source-frame mismatch")
        reasons = ["image_estimate_not_registered_gerber", "milestones_not_continuous_occupancy_evidence"]
        if e.get("inner_px") == 0 or e.get("boundary_sensitive_ids"):
            reasons.append("boundary_uncertain")
        review.append(dict(event=e["event"], droplet=e.get("id"), avi=e["avi_frame"], sdk=e["sdk"],
                           nominal_px=e.get("nominal_px"), inner_px=e.get("inner_px"), veto=reasons))
    return dict(input_sha256=hashlib.sha256(report.read_bytes()).hexdigest(), events=review,
                formal_ready=False, action="hold", control_output=False)


def read_audit(video, contact_report=None):
    video = Path(video)
    side = video.with_suffix
    det = side(".detection")
    files = [side(".capture.csv"), side(".timestamps.csv"), side(".recording.json"),
             det/"regions.csv", det/"returns.csv", det/"events.csv", det/"manifest.json"]
    capture = [key(r) for r in rows(files[0])]
    time_rows = list(rows(files[1]))
    written = [key(r) for r in time_rows]
    duration = sample_clock(capture)
    written_span = sample_clock(written)
    saved = set(written)
    if not saved.issubset(capture):
        raise ValueError("written key has no corresponding SDK delivery")
    masks = {}
    series = defaultdict(list)
    for r in rows(files[3]):
        k = key(r, "capture_identity")
        if k not in saved:
            continue
        inst = k, r["region_id"]
        if inst in masks:
            raise ValueError("ambiguous region/frame key")
        masks[inst] = r["data_valid"] == "True" and bool(r["mask_path"])
        times = [k[2], *(int(r[f]) for f in ("submitted_perf_ns","started_perf_ns","completed_perf_ns"))]
        for name, start, end in zip(("receive_to_submit","submit_to_job_start","roi_processing"),times,times[1:]):
            series[name].append((end-start)/1e6)
        series["receive_to_roi_completion"].append((times[-1]-k[2])/1e6)
    fresh = set()
    returns = set()
    for r in rows(files[4]):
        k = key(r)
        inst = k, r["region_id"]
        if inst not in masks:
            continue
        if inst in returns:
            raise ValueError("duplicate GUI return")
        returns.add(inst)
        age = (int(r["return_perf_ns"])-k[2])/1e6
        series["receive_to_gui_region"].append(age)
        if masks[inst] and r["fresh"] == "True" and 0 <= age <= 250:
            fresh.add(inst)
    seen = set()
    states = Counter()
    named = defaultdict(set)
    group_over = 0
    for r in rows(files[5]):
        if r["event"] != "move_observation":
            continue
        d = json.loads(r["detail"])
        k = int(d["epoch"]), int(r["capture_identity"]), int(d["ns"])
        if k not in saved:
            continue
        if k in seen:
            raise ValueError("duplicate tracking decision frame")
        seen.add(k)
        age = (int(r["host_perf_counter_ns"])-k[2])/1e6
        series["receive_to_group_tracking_event"].append(age)
        group_over += age > 250
        for rid, state in d["states"].items():
            states[state] += 1
            if (0 <= age <= 250 and state == "following" and d["centers"].get(rid) is not None
                    and masks.get((k, rid))):
                named[rid].add(k)
    per_id = {}
    for rid in sorted({rid for _, rid in masks}):
        samples = sorted(named[rid], key=lambda k: k[2])
        gaps = [(b[2]-a[2])/1e6 for a,b in zip(samples,samples[1:])]
        per_id[rid] = dict(timely_named_frames=len(samples), timely_gui_masks=sum(i==rid for _,i in fresh),
                           named_per_recording_second=len(samples)/duration if seen else None,
                           max_internal_named_gap_ms=max(gaps, default=None))
    rec = json.loads(files[2].read_text(encoding="utf-8"))
    manifest = json.loads(files[6].read_text(encoding="utf-8"))
    audit = dict(schema="chapter3_offline_timing_audit_v1", video=str(video.resolve()),
                input_sha256={f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files},
                scope="saved sidecars; host receive clock, not exposure; following is not verified identity",
                received=len(capture), written=len(saved), receive_fps=(len(capture)-1)/duration,
                saved_source_fps=(len(saved)-1)/written_span, capture_span_s=duration,
                sdk_missing=rec["continuity"]["sdk_missing_between_received"],
                local_recording_drops=rec["continuity"]["local_dropped_frames"],
                inspection_enabled=manifest["inspection_enabled"], inspection_completions=manifest["scan_completed"],
                joined_roi_jobs=len(masks), roi_jobs_without_gui_return=len(masks)-len(returns),
                gui_region_returns_over_250ms=sum(v>250 for v in series["receive_to_gui_region"]),
                group_events_over_250ms=group_over, tracking_states=dict(states),
                timing_ms={k: stats(v) for k,v in series.items()},
                per_id=per_id, unmeasured=["exposure_to_host","encoder_service_fps","gpu_memory",
                "preprocess","host_device_transfer","gpu_forward","postprocess","physical_identity_accuracy"],
                control_output=False)
    if contact_report is not None:
        audit["contact_review"] = review_legacy_contacts(
            Path(contact_report), video, {k:int(r["video_frame_index"]) for k,r in zip(written,time_rows)})
    return audit


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("video", type=Path)
    p.add_argument("--contact-report", type=Path, help="optional legacy contact_video report from this AVI")
    p.add_argument("--output", type=Path, help="new report only; never overwrites")
    args = p.parse_args()
    payload = json.dumps(read_audit(args.video, args.contact_report), ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as f:
            f.write(payload+"\n")
    else:
        print(payload)


if __name__ == "__main__":
    main()
