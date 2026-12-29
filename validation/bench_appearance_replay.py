"""Compare recorded material only. A reference with loaded cells is not an empty-chip calibration."""
import argparse
import csv
import time
from pathlib import Path
import cv2
import numpy as np

from dmf.vision.live_array_sites import rectify, measure, PITCH, POOLS
from dmf.vision.bench_reference import reference_sites
from dmf.layout import cell_from_electrode_id as cell


def replay(photo, video, start, out, count,model=None,probe=()):
    out.mkdir(parents=True,exist_ok=True)
    empty=rectify(cv2.imdecode(np.fromfile(photo,dtype=np.uint8),cv2.IMREAD_COLOR))
    predictor=None
    if model:
        from dmf.vision.native_inference import NativeTileG4Predictor
        from dmf.vision.bench_g4_sites import mask_sites,native_review
        predictor=NativeTileG4Predictor(model,batch_size=1)
    cap=cv2.VideoCapture(str(video));cap.set(cv2.CAP_PROP_POS_FRAMES,start)
    try:
        with (out/'sites.csv').open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.writer(f);w.writerow(('avi_index','electrode','B','G','R','reference','blue_green','g4_site','planning_site','compute_ms'))
            for j in range(count):
                ok,im=cap.read()
                if not ok:raise ValueError('Undecodable source frame')
                t=time.perf_counter_ns();rect,transform=rectify(im,with_transform=True)
                try:pools,sites=reference_sites(rect,empty)
                except ValueError:pools=sites=dict.fromkeys((*range(1,401),*POOLS),'参考不匹配')
                g4={};planning={};elapsed=''
                if predictor:
                    mask,=predictor.predict_batch([rect])
                    if '参考不匹配' not in sites.values():
                        pp,ss=native_review(mask,(pools,sites),im,transform,predictor,t+180_000_000)
                        planning={**pp,**ss}
                    elapsed=round((time.perf_counter_ns()-t)/1e6,2)
                    if not j:cv2.imencode('.png',mask)[1].tofile(out/'g4_mask.png')
                    if probe:
                        from dmf.vision.auto_move import locate_field
                        from dmf.vision.shadow_step import CoreGrid
                        grid=CoreGrid(locate_field(im).corners);records=[]
                        for i in probe:
                            poly=grid.polygon(i);cx,cy=poly.mean(axis=0)
                            x,y=np.clip(np.rint([cx-256,cy-256]),[0,0],[im.shape[1]-512,im.shape[0]-512]).astype(int)
                            crop=im[y:y+512,x:x+512]
                            local,=predictor.predict_batch([crop])
                            target=cv2.fillConvexPoly(np.zeros_like(local),np.rint(poly-[x,y]).astype(np.int32),1)!=0
                            records.append((start+j,i,float(np.mean(local[target]!=0))))
                            if not j:cv2.imencode('.png',np.hstack((crop,cv2.cvtColor(local,cv2.COLOR_GRAY2BGR))))[1].tofile(out/f'native_{i}.png')
                        with (out/'native_overlap.csv').open('a' if j else 'w',encoding='utf8',newline='') as nf:
                            nw=csv.writer(nf)
                            if not j:nw.writerow(('avi_index','electrode','mask_pixels_divided_by_electrode_pixels'))
                            nw.writerows(records)
                    p,s=mask_sites(mask,{**pools,**sites})
                    if '参考不匹配' not in sites.values():g4={**p,**s}
                base_p,base_s=measure(rect,range(1,401))
                for i in (*range(1,401),*POOLS):
                    y,x=cell(i);cy,cx=(y+3)*PITCH+PITCH//2,(x+3)*PITCH+PITCH//2
                    rgb=np.median(rect[cy-3:cy+4,cx-3:cx+4],axis=(0,1)).astype(int)
                    w.writerow((start+j,i,*rgb,(pools if i>400 else sites)[i],(base_p if i>400 else base_s)[i],
                                g4.get(i,''),planning.get(i,''),elapsed))
                if not j:
                    cv2.imencode('.png',np.hstack([empty,rect]))[1].tofile(out/'reference_and_observation.png')
    finally:cap.release()


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for arg in ('photo','video'):p.add_argument(arg,type=Path)
    p.add_argument('start',type=int);p.add_argument('out',type=Path);p.add_argument('--count',type=int,default=5)
    p.add_argument('--model',type=Path)
    p.add_argument('--probe',nargs='+',type=int,default=[])
    args=p.parse_args();replay(args.photo,args.video,args.start,args.out,args.count,args.model,args.probe)
