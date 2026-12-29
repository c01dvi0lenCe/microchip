"""Select the completed physical tasks, not an unfinished repeat or an inferred target list."""
import csv
import json
from pathlib import Path
import cv2


def read_case(root,name,count,*,phase=None,minimum=5):
    root=Path(root)
    excluded=[]
    if name=='ZJU':
        edit=root/'2026-11-30/成片/ZJU_214442'
        record=json.loads((edit/'剪辑记录.json').read_text(encoding='utf8'))
        video=edit/'ZJU_多液滴开环单步_精剪_91号电极遮罩.mp4'
        source=Path(record['source']);steps=Path(record['steps'])
        mapping=record['original_frame_for_each_output_frame'];excluded=[91]
        if record['start_index_base']!=0 or record['source_motion_interpolation']:
            raise ValueError('剪辑不能逐帧追溯')
    elif name=='CSE':
        stem='camera_20261201_182337_947523'
        source=video=root/'2026-12-01'/stem/(stem+'.avi')
        steps=Path('results/hardware_open_loop/20261201_182416_df0d4d9c/steps.csv')
        mapping=None
    else:raise ValueError(name)
    with source.with_suffix('.timestamps.csv').open(encoding='utf-8-sig',newline='') as f:ts=list(csv.DictReader(f))
    with steps.open(encoding='utf-8-sig',newline='') as f:
        events=list(csv.DictReader(f))
    receipts=[r for r in events if r['event'] in ('applied_confirmed','release_first_applied_confirmed')
              and (phase is None or int(r['phase'])==phase)]
    final=receipts[-1];targets=json.loads(final['positions']);anchor=int(final['host_perf_counter_ns'])
    ends=[int(r['host_perf_counter_ns']) for r in events if int(r['host_perf_counter_ns'])>anchor]
    manual=steps.with_name('manual_commands.csv')
    if manual.exists():
        with manual.open(encoding='utf-8-sig',newline='') as f:
            ends.extend(int(r['host_perf_counter_ns']) for r in csv.DictReader(f) if int(r['host_perf_counter_ns'])>anchor)
    stop=min(ends) if ends else None
    if not targets or set(targets.values()).intersection(excluded):raise ValueError('目标与排除区冲突')
    cap=cv2.VideoCapture(str(video))
    try:n=int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    finally:cap.release()
    if mapping is None:mapping=range(len(ts))
    if n!=len(mapping) or not n:raise ValueError('画面数与索引不一致')
    rows=[];last=-1
    for index,original in enumerate(mapping):
        if not 0<=original<len(ts) or original<last:raise ValueError('无效原帧索引')
        if original==last:continue
        last=original;r=ts[original]
        if int(r['video_frame_index'])!=original:raise ValueError('时间表原帧号不符')
        if int(r['host_receive_perf_counter_ns'])<=anchor:continue
        if stop is not None and int(r['host_receive_perf_counter_ns'])>=stop:continue
        rows.append(dict(media=index,avi=original,sdk=int(r['sdk_frame_number']),epoch=int(r['capture_epoch']),
                         received_ns=int(r['host_receive_perf_counter_ns'])))
    if len(rows)<minimum:raise ValueError('本拍回执后原帧不足')
    return dict(video=str(video),timestamp_source=str(source.with_suffix('.timestamps.csv')),steps=str(steps),
                excluded=excluded,phase=int(final['phase']),targets=targets,anchor=anchor),rows[-count:]


def decoded(case,rows):
    cap=cv2.VideoCapture(case['video'])
    index=rows[0]['media'];cap.set(cv2.CAP_PROP_POS_FRAMES,index)
    try:
        for r in rows:
            while index<r['media']:
                if not cap.grab():raise ValueError('视频读取中断')
                index+=1
            ok,image=cap.read()
            if not ok:raise ValueError(f"无法解码第 {index} 帧")
            index+=1
            yield r,image
    finally:cap.release()
