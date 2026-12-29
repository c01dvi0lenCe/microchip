"""Read finalized journals only; no camera, inference or actuator imports."""
import csv
import json
from pathlib import Path

import numpy as np


def recording_summary(video,directory):
    video,directory=Path(video),Path(directory)
    recording=json.loads(video.with_suffix('.recording.json').read_text(encoding='utf8'))
    manifest=json.loads((directory/'manifest.json').read_text(encoding='utf8'))
    def records(path):
        with path.open(encoding='utf-8-sig',newline='') as f:
            yield from csv.DictReader(f)
    def key(row,field):
        return (row['capture_epoch'],row[field],row['host_receive_perf_counter_ns'])
    saved={key(r,'sdk_frame_number') for r in records(video.with_suffix('.timestamps.csv'))}
    attempted=set();attempted_regions=set();mask_epochs={}
    masks=stale=matched_rows=0
    for r in records(directory/'regions.csv'):
        k=key(r,'capture_identity')
        if k not in saved:continue
        matched_rows+=1
        attempted.add(k)
        attempted_regions.add((k,r['region_id']))
        if manifest.get('same_frame_groups') and r['mask_path'] and r['data_valid']=='True':
            mask_epochs.setdefault(k,{})[r['region_id']]=r['epoch']
        masks+=bool(r['mask_path']);stale+='stale' in r['reason']
    ages=[];timely=set();returned_regions=set();joint={}
    for r in records(directory/'returns.csv'):
        k=key(r,'sdk_frame_number')
        if (k,r['region_id']) not in attempted_regions:continue
        returned_regions.add((k,r['region_id']))
        ages.append(float(r['return_age_ms']))
        if r['fresh']=='True':
            timely.add(k);joint.setdefault(k,set()).add(r['region_id'])
    group_stats={}
    if manifest.get('same_frame_groups'):
        ids={r['region_id'] for r in manifest['regions']}
        scheduled={};observations={};partial_keys=set();cohorts=set()
        if manifest.get('auto_move'):
            for r in records(directory/'events.csv'):
                if r['event']=='auto_group':
                    d=json.loads(r['detail'])
                    scheduled[str(d['epoch']),r['capture_identity'],str(d['ns'])]=set(d['ids'])
                    if not d.get('scene_complete',True):
                        cohorts.add((str(d['epoch']),r['capture_identity'],str(d['ns'])))
                elif r['event']=='move_observation':
                    d=json.loads(r['detail'])
                    observations[str(d['epoch']),r['capture_identity'],str(d['ns'])]=d
                elif r['event']=='partial_preview':
                    d=json.loads(r['detail'])
                    partial_keys.add((str(d['epoch']),r['capture_identity'],str(d['ns'])))
            ids=set().union(*scheduled.values()) if scheduled else set()
        index=video.with_suffix('.vision-session.json')
        mix=json.loads(index.read_text(encoding='utf8')).get('planned_mix_regions') if index.is_file() else None
        counts={};named_counts={};tentative_only=0;no_observation=0
        complete=longest=count=windows=unused=0
        previous=None;since=None
        for k in sorted(saved,key=lambda key:int(key[2])):
            epoch,sdk,ns=k[0],int(k[1]),int(k[2])
            profile=mask_epochs.get(k,{})
            expected=scheduled.get(k,set()) if manifest.get('auto_move') else ids
            if mix:
                expected=({mix['joint']} if mix['joint'] in profile else set(mix['separate']))
            if k in cohorts or not expected or joint.get(k)!=expected or profile.keys()!=expected:
                previous=None;count=unused=0;continue
            if mix:
                phase='joint' if mix['joint'] in expected else 'separate'
                counts[phase]=counts.get(phase,0)+1
            if manifest.get('auto_move'):
                obs=observations.get(k)
                if obs is None or set(obs['states'])!=expected:
                    no_observation+=1
                else:
                    n=sum(obs['states'][i]=='following' and obs['centers'].get(i) is not None for i in expected)
                    named_counts[str(n)]=named_counts.get(str(n),0)+1
                    tentative_only+=int(n==0 and bool(obs.get('tentative_centers')))
            if (previous is None or (epoch,sdk-1,profile)!=previous[:3]
                    or not 0<ns-previous[3]<=180_000_000):
                count=unused=0
            complete+=1;count+=1;longest=max(count,longest)
            if not unused:since=ns
            unused+=1
            if unused>=5 and ns-since>=250_000_000:windows+=1;unused=0
            previous=(epoch,sdk,profile,ns)
        group_stats=dict(timely_complete_group_frames=complete,group_longest_consecutive_frames=longest,
                         disjoint_timing_windows=windows,group_regions=sorted(ids))
        if mix:group_stats.update(planned_mix_regions=mix,timely_frames_by_mix_phase=counts)
        if manifest.get('auto_move'):
            group_stats.update(timely_frames_by_named_count=named_counts,
                timely_frames_with_tentative_but_no_named=tentative_only,
                timely_frames_without_matching_observation=no_observation,
                partial_preview_source_frames=len(partial_keys & saved))
            group_stats['cohort_only_attempt_frames']=len(cohorts & saved)
    c=recording['continuity']
    return dict(sdk_missing=c['sdk_missing_between_received'],local_recording_drops=c['local_dropped_frames'],
        recorded_frames=len(saved),recorded_without_task_attempt=len(saved-attempted),
        task_attempts_on_avi=len(attempted),journaled_masks_on_avi=masks,region_rows_on_avi=matched_rows,
        stale_at_detector=stale,
        received_by_gui=len(ages),not_received_by_gui=len(attempted_regions-returned_regions),timely_returns=len(timely),
        **group_stats,
        return_age_p95_ms=float(np.percentile(ages,95)) if ages else None,
        returned_over_250ms=sum(t>250 for t in ages),scan_completed=manifest['scan_completed'],
        inspection_enabled=manifest['inspection_enabled'],
        detection_slot_overwrites_including_warmup=manifest.get('input_overwrites_before_any_inference'),
        control_output=False)
