"""Offline partial-label adaptation. Never modifies a deployed package or talks to hardware."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time

import cv2
import numpy as np
import torch

from dmf.segmentation_research.deep_training import image_tensor, masked_bce_dice, matched_transform, epoch_order
from dmf.vision.g4_model import file_sha256
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.image_io import read_image, write_image


TRAIN=('W01','W02','W03','W04','R01','B01','N01')
TRAIN_VIDEOS={'camera_20261110_184411_635008.avi','camera_20261110_185426_974217.avi'}
SEED=269002
EPOCHS=14


def dump(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf8')


def array_hash(x):
    return hashlib.sha256(x.tobytes()).hexdigest()


def load_data(root):
    path=root/'人工复核归档'/'复核归档_v2.json'
    arc=json.loads(path.read_text(encoding='utf8'))
    if file_sha256(root/'manifest.json')!=arc['manifest_sha256']:raise ValueError('manifest mismatch')
    samples={}
    for r in arc['items']:
        sid=r['id']; folder=root/sid
        im=read_image(folder/'raw.png',cv2.IMREAD_COLOR)
        draft=read_image(folder/'draft.png',cv2.IMREAD_GRAYSCALE)
        if array_hash(im)!=r['raw_pixel_sha256'] or array_hash(draft)!=r['original_draft_sha256']:
            raise ValueError(f'{sid} review hash mismatch')
        if im.shape!=(512,512,3) or draft.shape!=(512,512) or sid in samples:raise ValueError(sid)
        if (sid in TRAIN)!=(r['video'] in TRAIN_VIDEOS):raise ValueError('video split mismatch')
        samples[sid]=(r,im,draft)
    if not set(TRAIN)<=samples.keys():raise ValueError('missing training sample')
    return arc,samples,path


def supervision(r,draft):
    # Only the reviewed silhouette and its visually isolated 12-pixel outer collar
    # are supervised. Other droplets in the same tile must not become negatives.
    if r['id'] not in TRAIN or r['video'] not in TRAIN_VIDEOS:raise ValueError('not a training video')
    fg=(draft!=0).astype('float32')
    if r['id']=='N01' and r['identity']=='空背景' and r['boundary']=='贴合' and not fg.any():
        valid=np.zeros_like(fg);valid[192:320,192:320]=1
    elif r['identity']=='样品液滴' and r['boundary']=='贴合' and fg.any():
        valid=cv2.dilate(fg,cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(25,25)))
    else:raise ValueError(f"unapproved center: {r['id']}")
    return fg,valid


def fit(root,base,out):
    arc,samples,review=load_data(root)
    predictor=NativeTileG4Predictor(base,device='cuda',batch_size=1)
    if predictor.manifest['weights_sha256']!=arc['weights_sha256']:raise ValueError('base mismatch')
    out.mkdir(parents=True,exist_ok=False)
    config=dict(base_weights_sha256=arc['weights_sha256'],review_sha256=file_sha256(review),
        train_ids=TRAIN,train_videos=sorted(TRAIN_VIDEOS),held_out_ids=sorted(set(samples)-set(TRAIN)),
        held_out_videos=sorted({r['video'] for r,_,_ in samples.values()}-TRAIN_VIDEOS),
        partial_supervision='approved center and 12px adjacent collar, N01 center 128px, all other pixels ignored',
        seed=SEED,epochs=EPOCHS,selection='fixed final epoch; no holdout selection',batch=1,
        optimizer='AdamW',lr=.00012,weight_decay=.0001,encoder_frozen=True,batchnorm_frozen=True,
        foreground_threshold=.5,device=torch.cuda.get_device_name(0),torch=torch.__version__,
        deployment=False,scope='same-day white adaptation; reviewed crops, not full-ROI GT',
        evaluation='best matching connected component IoU, all-mask target coverage; semantic identity probes separately')
    dump(out/'protocol.json',config)
    torch.manual_seed(SEED);torch.cuda.manual_seed_all(SEED)
    cv2.setNumThreads(1)
    model=predictor.model.eval();model.encoder.requires_grad_(False)
    for module in model.modules():
        if isinstance(module,torch.nn.modules.batchnorm._BatchNorm):module.requires_grad_(False)
    optimizer=torch.optim.AdamW((p for p in model.parameters() if p.requires_grad),lr=config['lr'],
                                weight_decay=config['weight_decay'])
    scaler=torch.amp.GradScaler('cuda')
    prepared={}
    masks=out/'supervised_pixels';masks.mkdir()
    for sid in TRAIN:
        r,img,mask=samples[sid];fg,valid=supervision(r,mask)
        prepared[sid]=(img[:,:,::-1].astype('float32')/255,fg,valid)
        if not write_image(masks/(sid+'.png'),np.where(valid,np.where(fg,255,0),128).astype('uint8')):
            raise OSError(sid)
    losses=[];t=time.monotonic()
    for epoch in range(1,EPOCHS+1):
        step=[]
        for idx in epoch_order(len(TRAIN),SEED,epoch):
            sid=TRAIN[idx];rgb,fg,valid,_=matched_transform(*prepared[sid],SEED,epoch,sid)
            x=image_tensor(rgb)[None].cuda();y=torch.from_numpy(fg)[None,None].cuda()
            v=torch.from_numpy(valid)[None,None].cuda()
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast('cuda',dtype=torch.float16):
                loss=masked_bce_dice(model(x),y,v)
            if not torch.isfinite(loss):raise RuntimeError('nonfinite loss')
            scaler.scale(loss).backward();scaler.unscale_(optimizer)
            norm=torch.nn.utils.clip_grad_norm_((p for p in model.parameters() if p.requires_grad),5.)
            if not torch.isfinite(norm):raise RuntimeError('nonfinite gradient')
            scaler.step(optimizer);scaler.update();step.append(loss.item())
        losses.append(dict(epoch=epoch,loss=float(np.mean(step)),steps=len(step)))
        dump(out/'loss.json',losses)
        print(f'epoch {epoch}: {np.mean(step):.5f}',flush=True)
    weights=out/'candidate_state.pt'
    torch.save({k:v.detach().cpu().clone() for k,v in model.state_dict().items()},weights)
    dump(out/'candidate.json',dict(schema='offline_g4_partial_label_candidate_v1',training_performed=True,
        weights=weights.name,weights_sha256=file_sha256(weights),base_sha256=config['base_weights_sha256'],
        protocol_sha256=file_sha256(out/'protocol.json'),seconds=time.monotonic()-t,
        steps=sum(s['steps'] for s in losses),deployment_allowed=False))
    if file_sha256(base/'unet_state.pt')!=arc['weights_sha256']:raise RuntimeError('base modified')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for key in ('root','base','out'):p.add_argument(key,type=Path)
    a=p.parse_args();os.environ.setdefault('CUBLAS_WORKSPACE_CONFIG',':4096:8')
    fit(a.root,a.base,a.out)
