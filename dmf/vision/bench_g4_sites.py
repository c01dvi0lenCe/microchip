"""Same-frame G4 occupancy on the rectified planning board. No electrode output."""
import cv2
import numpy as np
import time
from .bench_reference import SITES, INDEX, reference_sites
from .live_array_sites import PRESENT, CLEAR, UNKNOWN, SPANNING, POOLS, PITCH, measure

RULE='bench_g4_sites_v1'
LOCAL_RULE='bench_local_sites_v2'
SITE_INDEX={i:j for j,i in enumerate(SITES)}


def _local_state(tile):
    # Centre electrode = [32:96]^2; surrounding half-cell on every side is a cut-off guard.
    _,labels,stats,centers=cv2.connectedComponentsWithStats((tile!=0).astype('uint8'))
    region=labels[32:96,32:96]
    ids,counts=np.unique(region[region!=0],return_counts=True)
    if not len(ids) or counts.sum()<.22*region.size or (region[13:-13,13:-13]!=0).mean()<.36:return UNKNOWN
    k=ids[counts.argmax()]
    if counts.max()<.90*counts.sum():return UNKNOWN
    x,y,w,h,area=stats[k];cx,cy=centers[k]
    if min(x,y)<=0 or x+w>=128 or y+h>=128:return SPANNING
    return PRESENT if 32<=cx<96 and 32<=cy<96 and counts.max()/area>=2/3 else SPANNING


def phase_measure(rect,image,transform,predictor,appearance,*,targets=(),frame=0,deadline=None,inspect=None):
    """Whole-board discovery plus bounded local G4 passes on this actual source frame."""
    mask,=predictor.predict_batch([rect])
    hint={**appearance[0],**appearance[1]}
    components=cv2.connectedComponentsWithStats((mask!=0).astype('uint8'))
    pools,sites=mask_sites(mask,hint,components)
    for states in (pools,sites):
        for i,state in states.items():
            if state==PRESENT and hint.get(i)!=PRESENT:
                states[i]=SPANNING if hint.get(i)==SPANNING else UNKNOWN
    base={**pools,**sites}
    # A locally cleaner silhouette cannot overrule a whole-frame connected body.
    missing={i for i in SITES if hint.get(i)==PRESENT and base[i]==UNKNOWN}
    priority=set(targets)
    def rotation(items):
        items=sorted(items)
        if not items:return []
        start=(int(frame)*16)%len(items)
        return items[start:]+items[:start]
    todo=rotation(missing & priority)+rotation(missing-priority)
    visited=set()
    for batch in (todo[:16],todo[16:32]):
        if not batch or (deadline is not None and time.perf_counter_ns()>=deadline):break
        atlas=np.zeros((512,512,3),np.uint8);valid=[]
        for n,i in enumerate(batch):
            r,c=INDEX[SITE_INDEX[i]]
            scale=64/PITCH
            local=np.array([[scale,0,32-64*c],[0,scale,32-64*r],[0,0,1.]])@transform
            corners=cv2.perspectiveTransform(np.float32([[[0,0],[127,0],[127,127],[0,127]]]),np.linalg.inv(local))[0]
            if not (np.isfinite(corners).all() and (corners>=0).all() and
                    (corners<np.array(image.shape[1::-1])-1).all()):
                (pools if i in POOLS else sites)[i]=UNKNOWN;visited.add(i);continue
            valid.append((n,i))
            y,x=divmod(n,4)
            atlas[y*128:y*128+128,x*128:x*128+128]=cv2.warpPerspective(image,local,(128,128))
        if not valid:continue
        out,=predictor.predict_batch([atlas])
        for n,i in valid:
            y,x=divmod(n,4)
            state=_local_state(out[128*y:128*y+128,128*x:128*x+128])
            # Reservoirs can legitimately extend beyond a core-cell crop. Never infer
            # a separated drop or occupied pool from a truncated local component.
            if state==PRESENT or base[i]==UNKNOWN:(pools if i in POOLS else sites)[i]=state
            visited.add(i)
    skipped={i for i in missing-visited if base[i]==UNKNOWN}
    if inspect is not None:inspect(components,hint,sites)
    return pools,sites,hint,skipped


def mask_sites(mask,background,components=None):
    if mask.shape!=(26*PITCH,26*PITCH) or mask.dtype!=np.uint8:
        raise ValueError('G4 掩膜尺寸或类型不符')
    _,labels,stats,centers=components if components is not None else cv2.connectedComponentsWithStats((mask!=0).astype('uint8'))
    tiles=labels.reshape(26,PITCH,26,PITCH).transpose(0,2,1,3)[INDEX[:,0],INDEX[:,1]]
    cover=(tiles!=0).mean((1,2));middle=(tiles[:,5:-5,5:-5]!=0).mean((1,2))
    result={}
    for j,i in enumerate(SITES):
        state=UNKNOWN
        if cover[j]<.06 and background.get(i)==CLEAR:state=CLEAR
        elif cover[j]>=.22 and middle[j]>=.36:
            ids,counts=np.unique(tiles[j][tiles[j]>0],return_counts=True)
            k=ids[counts.argmax()]
            if counts.max()>=.90*counts.sum() and background.get(i)!=CLEAR:
                y,x=INDEX[j];cx,cy=centers[k]
                if i in POOLS:
                    if background.get(i)==PRESENT:state=PRESENT
                elif (x*PITCH<=cx<(x+1)*PITCH and y*PITCH<=cy<(y+1)*PITCH
                      and counts.max()/stats[k,cv2.CC_STAT_AREA]>=2/3):state=PRESENT
                else:state=SPANNING
        result[i]=state
    return {i:result[i] for i in POOLS},{i:result[i] for i in SITES if i not in POOLS}


def native_review(mask,appearance,image,transform,predictor,deadline,max_tiles=2):
    """Only replace a complete site's prediction; never stitch a cut-off body into a droplet."""
    hint={**appearance[0],**appearance[1]};p,s=mask_sites(mask,hint);initial={**p,**s}
    candidates=[j for j,i in enumerate(SITES) if hint.get(i)==PRESENT and initial[i]!=PRESENT]
    if not candidates or min(image.shape[:2])<512:return p,s
    coords=np.float32([[(x+.5)*PITCH,(y+.5)*PITCH] for y,x in INDEX])
    raw=cv2.perspectiveTransform(coords[None],np.linalg.inv(transform))[0]
    for _ in range(max_tiles):
        if not candidates or (deadline is not None and time.perf_counter_ns()>=deadline):break
        j=max(candidates,key=lambda j:np.sum(np.max(abs(raw[candidates]-raw[j]),axis=1)<150))
        x,y=np.clip(np.rint(raw[j]-256),[0,0],[image.shape[1]-512,image.shape[0]-512]).astype(int)
        patch,=predictor.predict_batch([image[y:y+512,x:x+512]])
        _,labels=cv2.connectedComponents((patch!=0).astype('uint8'))
        border=np.unique(np.r_[labels[0],labels[-1],labels[:,0],labels[:,-1]])
        truncated=np.isin(labels,border[border!=0]).astype('uint8')
        trans=transform@np.array([[1,0,x],[0,1,y],[0,0,1.]])
        def warp(m):return cv2.warpPerspective(m,trans,mask.shape[::-1],flags=cv2.INTER_NEAREST)
        complete=warp(np.ones_like(patch));bad=warp(truncated)
        pp,ss=mask_sites(warp(patch),hint)
        reviewed={j}
        for n in candidates:
            r,c=INDEX[n];sl=np.s_[r*PITCH:(r+1)*PITCH,c*PITCH:(c+1)*PITCH]
            if not complete[sl].all() or bad[sl].any():continue
            i=SITES[n];(p if i in POOLS else s)[i]=(pp if i in POOLS else ss)[i]
            reviewed.add(n)
        candidates=[n for n in candidates if n not in reviewed]
    return p,s


def segment_sites(rect,predictor,empty=None,appearance=None,*,image=None,transform=None,deadline=None):
    # One frozen forward pass for the whole board. Preserve the package's resize/restore.
    mask,=predictor.predict_batch([rect])
    if empty is not None:appearance=reference_sites(rect,empty)
    elif appearance is None:appearance=measure(rect,SITES)
    if image is None:pools,sites=mask_sites(mask,{**appearance[0],**appearance[1]})
    else:pools,sites=native_review(mask,appearance,image,transform,predictor,deadline)
    return pools,sites,mask
