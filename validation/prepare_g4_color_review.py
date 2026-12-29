"""Offline appearance triage from original AVI frames; produces no ground truth."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

from dmf.vision.auto_move import locate_field
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.shadow_step import CoreGrid
from dmf.vision.image_io import write_image

# Points are in a 960x640 locator view; saved crops are always native, not resized.
SAMPLES = [
    ('T01','1014_112318',879,(300,348)), ('T02','1014_112318',879,(370,392)),
    ('T03','1014_112318',879,(360,202)), ('T04','1125_193817',416,(204,346)),
    ('W01','1110_184411',2674,199), ('W02','1110_184411',2674,275),
    ('W03','1110_185426',5894,('white',(.38,.64))),
    ('W04','1110_185426',8000,('white',(.62,.50))),
    ('W05','1110_191525',10190,(468,388)), ('W06','1110_191525',14000,('white',(.47,.74))),
    ('R01','1110_184411',2674,29), ('R02','1110_191525',10190,(494,303)),
    ('B01','1110_184411',2674,302), ('B02','1125_193817',416,(278,278)),
    ('G01','1201_182337',711,(360,301)), ('G02','1201_182337',711,(490,178)),
    ('N01','1110_184411',2674,44), ('N02','1125_193817',416,(256,416)),
    ('N03','1125_193817',416,(389,220))
]
NAMES={'T':'无色轮廓','W':'白滴候选','R':'红滴对照','B':'蓝滴对照','G':'绿滴对照','N':'背景 / 干扰候选'}


def digest(raw):return hashlib.sha256(raw).hexdigest()


def take(cap,idx):
    if not cap.set(cv2.CAP_PROP_POS_FRAMES,idx):raise ValueError(f'seek failed: {idx}')
    ok,im=cap.read()
    if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=idx+1:raise ValueError(f'decode failed: {idx}')
    return im


def center(im,point):
    h,w=im.shape[:2]
    if isinstance(point,tuple) and point[0]!='white':
        return np.float64(point)*[w/960,h/640]
    field=locate_field(im)
    if field is None:raise ValueError('core not located')
    if isinstance(point,int):return CoreGrid(field.corners).polygon(point).mean(axis=0)
    shrink=.25
    small=cv2.resize(im,None,fx=shrink,fy=shrink,interpolation=cv2.INTER_AREA)
    bright=(np.min(small,axis=2)>208).astype('uint8')
    _,_,stats,centers=cv2.connectedComponentsWithStats(bright)
    centers=centers[1:]/shrink
    candidates=[xy for xy,st in zip(centers,stats[1:]) if .30<(st[4]/(field.pitch*shrink)**2)<2.4
                and cv2.pointPolygonTest(np.float32(field.corners),tuple(xy),True)>field.pitch*.2]
    if not candidates:raise ValueError('no white proposal')
    return min(candidates,key=lambda p:np.linalg.norm(p-[w*point[1][0],h*point[1][1]]))


def propose(crop,kind):
    out=np.zeros(crop.shape[:2],np.uint8)
    b,g,r=cv2.split(crop)
    if kind=='T':
        gray=cv2.cvtColor(crop,cv2.COLOR_BGR2GRAY)
        edges=cv2.Canny(cv2.GaussianBlur(gray,(5,5),0),18,55)
        fg=cv2.morphologyEx(edges,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
    elif kind=='N':return out,'无目标轮廓草稿；未认定为负样本'
    elif kind=='W':fg=np.uint8(np.min(crop,axis=2)>195)
    elif kind=='R':fg=np.uint8((g<42)&(b<48)&(r>58))
    else:fg=np.uint8((r<55)&(g<68)&(b<90))
    contours,_=cv2.findContours(fg,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)
    valid=[]
    for c in contours:
        x,y,w,h=cv2.boundingRect(c);area=cv2.contourArea(c)
        if x<=0 or y<=0 or x+w>=512 or y+h>=512 or area<250:continue
        if cv2.pointPolygonTest(c,(256.,256.),False)<0:continue
        if kind=='T' and (area/(w*h)<.48 or min(w,h)<.55*max(w,h)):continue
        valid.append(c)
    if not valid:return out,'未提取到完整围线；不要补猜'
    cv2.drawContours(out,[max(valid,key=cv2.contourArea)],-1,255,-1)
    return out,'图像边缘草稿（非 G4、非真值）'


def save(path,image):
    if not write_image(path,image):raise OSError(path)


def build(source,model,out):
    if out.exists():raise FileExistsError(f'保留已有复核目录：{out}')
    predictor=NativeTileG4Predictor(model,device='auto',batch_size=1)
    out.mkdir(parents=True)
    items=[];thumbs=[];stamps={}
    for sid,code,idx,point in SAMPLES:
        paths=list(source.rglob(f'camera_2026{code}_*.avi'))
        if len(paths)!=1:raise ValueError(f'{code}: expected exactly one original')
        avi=paths[0];cap=cv2.VideoCapture(str(avi))
        folder=out/sid;folder.mkdir()
        try:
            before,im,after=[take(cap,n) for n in (idx-16,idx,idx+16)]
            h,w=im.shape[:2]
            xy=np.clip(np.rint(center(im,point)-256),[0,0],[w-512,h-512]).astype(int)
            x,y=map(int,xy);roi=np.s_[y:y+512,x:x+512]
            crop=im[roi].copy()
            native,=predictor.predict_batch([crop])
            draft,desc=propose(crop,sid[0])
            overlay=crop.copy()
            contours,_=cv2.findContours(draft,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
            cv2.drawContours(overlay,contours,-1,(255,207,30),3)
            for name,view in [('raw',crop),('g4',native),('draft',draft),('overlay',overlay),
                              ('before',before[roi]),('after',after[roi])]:
                save(folder/(name+'.png'),view)
            # Keep a wide view so a cropped arc can still be interpreted in context.
            wide=cv2.resize(im,(960,640),interpolation=cv2.INTER_AREA)
            cv2.rectangle(wide,(x*960//w,y*640//h),((x+512)*960//w,(y+512)*640//h),(255,207,30),2)
            save(folder/'context.jpg',wide)
            if avi not in stamps:
                with avi.with_suffix('.timestamps.csv').open(encoding='utf-8-sig',newline='') as f:
                    stamps[avi]={int(s['video_frame_index']):s for s in csv.DictReader(f)}
            ts=stamps[avi][idx]
            items.append(dict(id=sid,category=NAMES[sid[0]],video=avi.name,source=str(avi.resolve()),
                frame=idx,sdk=ts.get('sdk_frame_number'),capture_group=avi.parent.name,roi=[x,y,512,512],
                near_frames=[idx-16,idx+16],time=ts.get('host_time_local'),electrode_hint=point if isinstance(point,int) else None,
                raw_pixel_sha256=digest(crop.tobytes()),model_mask_sha256=digest(native.tobytes()),
                draft_method=desc,draft_area_px=int(np.count_nonzero(draft)),review_status='pending',split='unassigned'))
            thumbs.append((sid,Image.fromarray(cv2.cvtColor(crop,cv2.COLOR_BGR2RGB))))
        finally:cap.release()
    for name,chosen,cols in [('透明候选',thumbs[:4],2),('全部候选',thumbs,5)]:
        size=225;page=Image.new('RGB',(cols*size,((len(chosen)+cols-1)//cols)*(size+24)),'white')
        draw=ImageDraw.Draw(page)
        for j,(sid,img) in enumerate(chosen):
            left,top=(j%cols)*size,(j//cols)*(size+24)
            draw.text((left+6,top+3),sid,fill='black')
            page.paste(img.resize((size,size),Image.Resampling.LANCZOS),(left,top+22))
        page.save(out/(name+'.jpg'),quality=94)
    meta=dict(schema='g4_color_triage_v1',weights_sha256=predictor.manifest['weights_sha256'],
              training=False,ground_truth_count=0,frame_index_base=0,items=items)
    content=json.dumps(meta,indent=2,ensure_ascii=False)
    (out/'manifest.json').write_text(content,encoding='utf-8')
    template=Path(__file__).with_name('g4_appearance_review.html').read_text(encoding='utf-8')
    (out/'打开复核.html').write_text(template.replace('/*MANIFEST*/null',content.replace('<','\\u003c')),encoding='utf-8')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('source','model','out'):p.add_argument(name,type=Path)
    args=p.parse_args();build(args.source,args.model,args.out)
