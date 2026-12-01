"""Rebuild the tables from the bundled records; no camera, serial, or video editing."""
import csv
import json
from bisect import bisect_left
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def rows(p):
    with p.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def table(name, data):
    with (ROOT / name).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(data[0]))
        w.writeheader()
        w.writerows(data)


def audit(letter, phases, targets):
    folder = ROOT / letter
    run = folder / "execution"
    m = load(run / "manifest.json")
    plan = load(folder / "plan" / (letter + ".json"))
    steps = rows(run / "steps.csv")
    manual = rows(run / "manual_commands.csv")
    events = rows(run / "electrode_events.csv")
    live = rows(run / "实时位置核对.csv")
    stamps = rows(next((folder / "camera").glob("*.timestamps.csv")))
    idx = {(int(r["capture_epoch"]), int(r["sdk_frame_number"])): i for i, r in enumerate(stamps)}
    rx = [int(r["host_receive_perf_counter_ns"]) for r in stamps]
    assert len(idx) == len(stamps) and all(a < b for a,b in zip(rx,rx[1:]))
    scan = [json.loads(line) for line in (folder / "review" / "全阵列逐帧.jsonl").read_text(encoding="utf8").splitlines()]
    summary = load(folder / "review" / "summary.json")
    assert len(scan) == len(stamps) == summary["decoded"]
    for i,r in enumerate(scan):
        assert (i, rx[i], i) == (r["avi"], r["received_ns"], idx[r["epoch"], r["sdk"]])
    for r in live:
        i = idx[int(r["sdk_epoch"]), int(r["sdk_frame"])]
        assert rx[i] == int(r["receive_perf_ns"])
    routes = m["routes"]
    assert routes == plan["routes"] and m["status"] == "command_sequence_complete"
    assert not m["simulation"] and not m["vision_used_for_advancement"]
    prev = {}
    count = m["global_frames"]
    peak = 0
    peak_phase = []
    for k in range(count):
        pos = {d: v[min(k,len(v)-1)] for d,v in routes.items() if v[min(k,len(v)-1)] is not None}
        moves = {d:(prev[d],v) for d,v in pos.items() if d in prev and prev[d]!=v}
        sr = [r for r in steps if int(r["phase"]) == k]
        requests = [r for r in sr if r["event"] in {"request", "stretch_request","release_first_request"}]
        acks = [r for r in sr if r["event"] in {"applied_confirmed","release_first_applied_confirmed"}]
        assert len(acks) == 1 and json.loads(acks[0]["positions"]) == pos
        start = int(requests[0]["host_perf_counter_ns"])
        end = int(acks[0]["host_perf_counter_ns"])
        assert rx[0] <= start <= end <= rx[-1]
        here = [r for r in live if int(r["phase"])==k]
        frame_ids = [idx[int(r["sdk_epoch"]),int(r["sdk_frame"])] for r in here]
        n = len(moves)
        if n > peak:
            peak,peak_phase = n,[]
        if n == peak:
            peak_phase.append(k)
        phases.append(dict(pattern=letter,phase=k,planned_moves=n,newly_listed=len(set(pos)-set(prev)),
                           move_edges=" ".join(f"{d}:{a}>{b}" for d,(a,b) in moves.items()),
                           request_perf_ns=start,phase_ack_logged_perf_ns=end,
                           avi_first_at_or_after_request=bisect_left(rx,start),
                           avi_first_at_or_after_phase_ack=bisect_left(rx,end),
                           live_rows=len(here),first_live_avi=min(frame_ids,default=""),
                           last_live_avi=max(frame_ids,default=""),
                           max_simultaneous_stable_expected_sites=max(
                               (sum(s=="可见" for s in json.loads(r["stable_positions"]).values()) for r in here),default="")))
        prev=pos
    final=scan[-1]
    by_cell={v:d for d,v in prev.items()}
    assert len(by_cell)==len(routes)
    stable=set(final["stable"])
    for cell in sorted(set(by_cell)|stable|set(final["spanning"])):
        state=("stable" if cell in stable else "spanning" if cell in final["spanning"] else
               "visible" if cell in final["present"] else "uncertain" if cell in final["unknown"] else "not_seen")
        targets.append(dict(pattern=letter,electrode=cell,planned_task=by_cell.get(cell,""),final_avi=final["avi"],final_sdk=final["sdk"],visual_state=state))
    first,last=[next(r for r in phases if r["pattern"]==letter and r["phase"]==k) for k in (0,count-1)]
    arrivals=len(stable&set(by_cell))
    rec=summary["recording"]
    return dict(pattern=letter,planned_droplets=len(routes),targets=len(by_cell),
                final_stable_targets=arrivals,final_target_coverage_pct=round(100*arrivals/len(by_cell),2),
                last_driven_phase_peak_stable=last["max_simultaneous_stable_expected_sites"],
                extra_stable_electrodes=" ".join(map(str,sorted(stable-set(by_cell)))),
                planned_peak_moves=peak,peak_phases=" ".join(map(str,peak_phase)),
                physical_peak_simultaneous_motion="NA",unique_physical_droplets="NA",
                global_states_including_0=count,transitions=count-1,
                request_to_final_phase_ack_s=round((last["phase_ack_logged_perf_ns"]-first["request_perf_ns"])/1e9,3),
                video_receive_span_s=round(rec["capture_host_duration_s"],3),
                frames=len(scan),sdk_gaps=rec["sdk_missing_between_received"],local_drops=rec["local_dropped_frames"],
                live_observations=len(live),fresh_logged_age_p95_ms=summary["live"]["age_ms"]["95"],
                refill_pauses=sum(r["event"]=="refill_pause" for r in steps),
                extra_manual_intents_applied=len({r["intent_id"] for r in manual if r["event"]=="applied_confirmed"}),
                applied_transactions=sum(r["event"]=="applied" for r in events),
                transport_retries_observed="NA",
                protocol_retransmitted_sequences=len({r["sequence"] for r in events if r["event"]=="send_requested" and int(r["attempt"] or 0)>1}))


if __name__ == "__main__":
    phases, targets = [], []
    summary = [audit(p,phases,targets) for p in ("CSE","ZJU")]
    table("summary.csv",summary)
    table("phase_timeline.csv",phases)
    table("target_check.csv",targets)
    for r in summary:
        print(r)
