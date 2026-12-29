"""Archive cumulative appearance reviews. Object labels never imply a full-ROI mask."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil

import cv2
import numpy as np

from dmf.vision.image_io import read_image, write_image


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def review_rows(pack, exports):
    reference={r['id']:r for r in pack['items']}
    order=sorted(exports,key=lambda p:datetime.fromisoformat(load(p)['reviewed_at']))
    merged={}
    for path in order:
        data=load(path)
        if (data['schema']!='g4_appearance_identity_review_v1' or data['semantic_ground_truth'] is not False
                or data['weights_sha256']!=pack['weights_sha256']):
            raise ValueError(f'Incompatible review: {path}')
        seen=set()
        for item in data['items']:
            sid=item['id']
            if sid not in reference or sid in seen:raise ValueError(f'Unknown or duplicate ID: {sid}')
            seen.add(sid)
            if any(item[k]!=reference[sid][k] for k in ('video','frame','roi','raw_pixel_sha256')):
                raise ValueError(f'Source mismatch: {sid}')
            fields={k:item[k] for k in ('identity','boundary','notes')}
            if sid in merged and any(v and fields[k]!=v for k,v in merged[sid].items()):
                raise ValueError(f'Non-cumulative revision at {sid}: inspect both originals')
            merged[sid]=fields
        if seen!=reference.keys():raise ValueError(f'Incomplete ID set: {path}')
    return order,merged


def line(points):
    return np.rint(points).astype(np.int32).reshape(-1,1,2)


def dark_body(im,seed):
    b,g,r=cv2.split(im)
    fg=((b.astype(np.int16)-r>12)&(g<66)&(r<54)).astype(np.uint8)
    _,labels=cv2.connectedComponents(fg)
    k=labels[seed[1],seed[0]]
    if not k:raise ValueError('Expected a dark sample at the visual seed')
    mask=np.uint8(labels==k)*255
    cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(mask,cs,-1,255,-1)
    return mask


def corrected(sid,im):
    # These landmarks refer only to the inspected native crops, not a runtime rule.
    if sid=='T04':
        anchors=[(145,245),(156,175),(186,124),(229,101),(270,98),(315,109),
                 (358,136),(387,177),(401,226),(406,270),(398,310),(379,350),
                 (345,380),(304,396),(260,399),(222,384),(185,356),(161,316),(148,272)]
        ellipse=cv2.fitEllipse(line(anchors))
        mask=np.zeros(im.shape[:2],np.uint8)
        cv2.ellipse(mask,ellipse,255,-1)
        return mask,None
    if sid=='B02':return dark_body(im,(255,255)),None
    # An open boundary has no implied foreground side. Preserve it as a line, not a filled polygon.
    return dark_body(im,(39,421)),line([(369,0),(352,49),(333,98),(313,148),(295,196),
                                       (277,245),(258,296),(239,347),(221,395),(204,445),(181,511)])


def collect(root,paths,out,explicit_n02):
    pack=load(root/'manifest.json')
    order,labels=review_rows(pack,paths)
    if out.exists():raise FileExistsError(out)
    out.mkdir(parents=True);rows=[];previews=[]
    for path in order:shutil.copy2(path,out/path.name)
    fingerprints={'T04':'04327f6ef0f313a2327288589575567e2fa93f0cf4a9ce8ce725c54634841c57',
                  'B02':'cba187656e43e3c89f82967fd76b037030ac46be9f6ca1f05d33f40f5786916b',
                  'N02':'1778d6af6afe87863e138df4d3bfd55044afde28830f141737c2c79dbc1900c9'}
    for src in pack['items']:
        sid=src['id'];lab=labels[sid];folder=root/sid
        im=read_image(folder/'raw.png',cv2.IMREAD_COLOR)
        pred=read_image(folder/'g4.png',cv2.IMREAD_GRAYSCALE)
        draft=read_image(folder/'draft.png',cv2.IMREAD_GRAYSCALE)
        if (digest(im.tobytes())!=src['raw_pixel_sha256'] or digest(pred.tobytes())!=src['model_mask_sha256']
                or np.count_nonzero(draft)!=src['draft_area_px']):raise ValueError(f'Changed image: {sid}')
        def outline(m):
            cs,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
            pic=im.copy();cv2.drawContours(pic,cs,-1,(255,207,30),3)
            return pic
        if not np.array_equal(outline(draft),read_image(folder/'overlay.png',cv2.IMREAD_COLOR)):
            raise ValueError(f'Draft not matched to the reviewed display: {sid}')
        row=dict(src,**lab);row.update(review_status='operator_identity_review',full_roi_gt=False,
            original_draft_sha256=digest(draft.tobytes()),trainable=False)
        if lab['identity']=='样品液滴' and lab['boundary']=='贴合' and draft.any():
            row['g4_fraction_of_reviewed_center_draft']=np.count_nonzero((pred!=0)&(draft!=0))/np.count_nonzero(draft)
        if lab['boundary']=='需要修改' and fingerprints.get(sid)==src['raw_pixel_sha256'] and (sid!='N02' or explicit_n02):
            mask,edge=corrected(sid,im);overlay=outline(mask)
            if edge is not None:
                row['operator_addendum']={'source':'chat','verbatim':'两者都是液滴',
                    'objects':['中央透明弧边所属大滴','左下角局部深色小滴'],'large_drop_interior_side':'unknown'}
                cv2.polylines(overlay,[edge],False,(32,193,255),3)
                row['open_boundary_xy']=edge.reshape(-1,2).tolist()
            row['pending_mask']=f'{sid}_draft_v2.png';row['pending_mask_approved']=False
            if not write_image(out/row['pending_mask'],mask):raise OSError(sid)
            pair=np.hstack((im,overlay));pair=cv2.resize(pair,(720,360),interpolation=cv2.INTER_AREA)
            header=np.full((32,720,3),248,np.uint8)
            for x,title in [(8,sid+' | Original'),(368,'Revised draft')]:
                cv2.putText(header,title,(x,23),cv2.FONT_HERSHEY_SIMPLEX,.6,(40,40,40),1,cv2.LINE_AA)
            previews.append(np.vstack((header,pair)))
        rows.append(row)
    if previews and not write_image(out/'轮廓复核对照.jpg',np.vstack(previews)):raise OSError('contact sheet')
    result=dict(schema='g4_appearance_review_archived_v1',weights_sha256=pack['weights_sha256'],
                manifest_sha256=digest((root/'manifest.json').read_bytes()),full_roi_gt_count=0,training=False,
                originals=[dict(name=p.name,exported_at=load(p)['reviewed_at'],sha256=digest(p.read_bytes())) for p in order],
                counts=dict(Counter(r['identity'] for r in rows)),items=rows)
    (out/'复核归档.json').write_text(json.dumps(result,indent=2,ensure_ascii=False),encoding='utf8')
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('pack',type=Path);p.add_argument('out',type=Path);p.add_argument('exports',type=Path,nargs='+')
    p.add_argument('--n02-both',action='store_true',help='Apply the explicit operator clarification to this fingerprint only')
    a=p.parse_args();result=collect(a.pack,a.exports,a.out,a.n02_both);print(result['counts'])
