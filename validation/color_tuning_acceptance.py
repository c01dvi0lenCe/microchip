"""Offline paired evaluation on original capture frames, using the ordinary frozen G4 threshold."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import time

import cv2
import numpy as np
import torch

from .color_tuning_trial import TRAIN, dump, load_data
from .prepare_g4_color_review import take
from dmf.vision.auto_move import locate_field
from dmf.vision.g4_model import file_sha256
from dmf.vision.image_io import write_image
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.whole_chip_geometry import extract_tile, plan_tiles, stitch_core


def load_pair(base,run):
    meta=json.loads((run/'candidate.json').read_text(encoding='utf8'))
    if meta['schema']!='offline_g4_partial_label_candidate_v1' or meta['deployment_allowed']:
        raise ValueError('not an offline trial')
    wf=run/'candidate_state.pt'
    if file_sha256(wf)!=meta['weights_sha256'] or file_sha256(base/'unet_state.pt')!=meta['base_sha256']:
        raise ValueError('weights not matched to trial')
    old=NativeTileG4Predictor(base,device='auto',batch_size=1)
    new=NativeTileG4Predictor(base,device=old.device,batch_size=1)
    new.model.load_state_dict(torch.load(wf,weights_only=True,map_location='cpu'));new.model.eval()
    return old,new


def scan(im,field,predictor):
    start=time.perf_counter()
    mask=np.zeros(im.shape[:2],dtype=np.uint8)
    tiles=plan_tiles(im.shape,field.roi)
    for tile in tiles:
        pred,=predictor.predict_batch([extract_tile(im,tile)])
        stitch_core(mask,pred,tile)
    return mask,round(1000*(time.perf_counter()-start),1),len(tiles)


def contour(im,mask):
    pic=im.copy()
    cs,_=cv2.findContours(mask,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(pic,cs,-1,(255,230,5),2,cv2.LINE_AA)
    return pic


def save_image(path,img):
    if not write_image(path,img):raise OSError(path)


def measures(sid,row,raw_mask,gt):
    mask=raw_mask!=0
    result={'fg_pixels':int(mask.sum())}
    if row['identity']=='样品液滴' and row['boundary']=='贴合' and gt.any():
        target=gt!=0
        n,labels,stats,_=cv2.connectedComponentsWithStats(raw_mask)
        overlap=np.bincount(labels[target],minlength=n)[1:]
        union=stats[1:,cv2.CC_STAT_AREA]+target.sum()-overlap
        result['best_object_iou']=float((overlap/union).max()) if len(union) else 0.
        result['target_coverage']=float(mask[target].mean())
    # Diagnostic windows only, not human pixel masks or an arrival criterion.
    if sid in ('B02','T04','N02'):
        probes={'B02':[(255,255)],'T04':[(250,240)],'N02':[(135,250),(38,421),(381,252)]}[sid]
        result['probe_fraction']=[float(mask[y-12:y+13,x-12:x+13].mean()) for x,y in probes]
    if sid in ('T01','T02','T03','N01','N03'):
        x,y,r={'T01':(256,256,220),'T02':(256,256,145),'T03':(256,256,80),
               'N01':(256,256,64),'N03':(260,250,32)}[sid]
        yy,xx=np.ogrid[:512,:512]
        result['foreground_in_negative_window_px']=int(np.sum(mask&((yy-y)**2+(xx-x)**2<=r*r)))
    return result


def evaluate(root,base,run):
    _,samples,review=load_data(root)
    protocol=json.loads((run/'protocol.json').read_text(encoding='utf8'))
    if file_sha256(review)!=protocol['review_sha256']:raise ValueError('review changed after training')
    predictors=load_pair(base,run)
    dest=run/'evaluation';dest.mkdir(exist_ok=False)
    results={};groups=defaultdict(list)
    for sid,(r,im,draft) in samples.items():
        mode='train' if sid in TRAIN else 'held_out_video'
        result=results[sid]=dict(role=mode,video=r['video'],frame=r['frame'],identity=r['identity'])
        paths=dest/sid;paths.mkdir();save_image(paths/'raw.png',im)
        for title,pr in zip(('old','new'),predictors):
            mask,=pr.predict_batch([im])
            save_image(paths/(title+'.png'),mask);save_image(paths/(title+'_overlay.jpg'),contour(im,mask))
            result[title]=measures(sid,r,mask,draft)
        if sid not in TRAIN:groups[r['source'],r['frame']].append(sid)
    dump(dest/'crops.json',results)
    scans=[];series={}
    for (source,idx),ids in groups.items():
        cap=cv2.VideoCapture(source)
        try:
            im=take(cap,idx);field=locate_field(im)
            rec=dict(video=Path(source).name,frame=idx,ids=ids,field_located=field is not None)
            if field is not None:
                a,b,w,h=field.roi;rec['observed_roi']=list(field.roi)
                for name,pr in zip(('old','new'),predictors):
                    mask,ms,nt=scan(im,field,pr)
                    view=contour(im[b:b+h,a:a+w],mask[b:b+h,a:a+w])
                    fn=f'scan_{ids[0]}_{name}.jpg';save_image(dest/fn,cv2.resize(view,(880,round(h*880/w)),interpolation=cv2.INTER_AREA))
                    rec[name]=dict(ms=ms,tiles=nt,overview=fn,sites={})
                    for sid in ids:
                        r,_,gt=samples[sid];x,y,c,d=r['roi']
                        if not(a<=x and x+c<=a+w and b<=y and y+d<=b+h):
                            rec[name]['sites'][sid]=None;continue
                        local=mask[y:y+d,x:x+c];rec[name]['sites'][sid]=measures(sid,r,local,gt)
                print(f"blind scan {ids} : {rec['new']['ms']} ms",flush=True)
            scans.append(rec)
            # Consecutive AVI frames, fixed native observation region. Reference labels
            # only exist at idx; never copy its silhouette to adjacent timestamps.
            for j in range(5):
                if j:
                    ok,im=cap.read()
                    if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=idx+j+1:raise ValueError('frame gap in replay')
                for sid in ids:
                    r=samples[sid][0];x,y,c,d=r['roi'];patch=im[y:y+d,x:x+c]
                    t=time.perf_counter_ns();pm,=predictors[1].predict_batch([patch])
                    series.setdefault(sid,[]).append(dict(avi_index=idx+j,predict_ms=(time.perf_counter_ns()-t)/1e6,
                        predicted_pixels=int(np.count_nonzero(pm)),
                        center_patch_foreground_fraction=float(np.mean(pm[244:269,244:269]!=0))))
        finally:cap.release()
    dump(dest/'full_chip.json',scans);dump(dest/'five_frames.json',series)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('root','base','run'):p.add_argument(name,type=Path)
    a=p.parse_args();evaluate(a.root,a.base,a.run)
