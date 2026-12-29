"""Review one nominated outlet in an original AVI; no live timing or electrode output."""
import argparse
import json
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.reservoir_watch import OutletSeed, OutletWatch
from dmf.vision.whole_chip_geometry import Tile, components, extract_tile, plan_tiles, stitch_core
from validation.replay_group_step import read_csv, write_csv


def run(video, output, reservoir, first, second, start, end):
    stamps = read_csv(video.with_suffix('.timestamps.csv'))
    if not 0 <= start <= end < len(stamps):
        raise ValueError('invalid AVI interval')
    cap = cv2.VideoCapture(str(video))
    rows, transitions = [], []
    try:
        if not cap.isOpened() or not cap.set(cv2.CAP_PROP_POS_FRAMES, start):
            raise ValueError('cannot open or seek AVI')
        shape = (int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)), int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), 3)
        seed = OutletSeed(reservoir, tuple(first), tuple(second), (0, 0, shape[1], shape[0]))
        watch = OutletWatch(seed)
        model = NativeTileG4Predictor('models/g4_unet', batch_size=1)
        output.mkdir(parents=True, exist_ok=False)
        for i in range(start, end + 1):
            ok, img = cap.read()
            stamp = stamps[i]
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES)) != i + 1 or int(stamp['video_frame_index']) != i:
                raise ValueError('AVI/timestamp mismatch')
            region = watch.region
            x, y, w, h = region.roi
            tiles = plan_tiles(shape, region.roi)
            mask = np.zeros((h, w), np.uint8)
            for t in tiles:
                pred = model.predict_batch([extract_tile(img, t)])[0]
                stitch_core(mask, pred, Tile(t.core_x-x, t.core_y-y, t.core_w, t.core_h))
            parts = []
            for part in components(mask):
                u, v = part['centroid_px']
                l, k, a, b = part['bbox_xywh']
                parts.append(dict(area_px=part['area_px'], centroid_px=(u+x, v+y), bbox_xywh=(l+x, k+y, a, b)))
            sdk = int(stamp['sdk_frame_number'])
            watch.observe(region, parts, source=(video.name, stamp['capture_epoch']), frame_id=sdk,
                          seconds=float(stamp['receive_relative_s']))
            if not rows or rows[-1]['state'] != watch.state or i == end:
                crop = img[y:y+h, x:x+w].copy()
                contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                cv2.drawContours(crop, contours, -1, (90, 240, 80), 2)
                name = f'{i:05d}_{watch.state}.png'
                cv2.imencode('.png', crop)[1].tofile(output/name)
                transitions.append(dict(avi=i, state=watch.state, image=name))
            rows.append(dict(avi=i, sdk=sdk, capture_epoch=stamp['capture_epoch'], time_s=stamp['receive_relative_s'],
                             roi=region.roi, tiles=len(tiles), state=watch.state,
                             center=watch.center if watch.state=='following' else None))
    finally:
        cap.release()
    write_csv(output/'frames.csv', rows)
    summary = dict(video=str(video), scope='offline replay; not live latency, arrival, or source identity verification',
                   reservoir=reservoir, first=first, second=second, frames=len(rows),
                   state_counts=dict(Counter(r['state'] for r in rows)), transitions=transitions,
                   full_frame_tiles=len(plan_tiles(shape)), local_tiles=sorted({r['tiles'] for r in rows}),
                   weights_sha256=model.manifest['weights_sha256'], control_output=False)
    (output/'summary.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=True))


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('video', type=Path)
    p.add_argument('output', type=Path)
    p.add_argument('--reservoir', type=int, required=True)
    for key in ('first', 'second'):
        p.add_argument('--'+key, type=int, nargs=2, required=True)
    for key in ('start', 'end'):
        p.add_argument('--'+key, type=int, required=True)
    run(**vars(p.parse_args()))
