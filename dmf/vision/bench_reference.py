"""Read-only site evidence relative to an operator-confirmed empty chip, not a dye classifier."""
import cv2
import numpy as np
from dmf.layout import cell_from_electrode_id as cell
from .live_array_sites import CLEAR, PRESENT, UNKNOWN, SPANNING, PITCH, POOLS
from .empty_board import BackgroundMismatch

SITES=tuple(range(1,401))+tuple(range(401,417,2))+POOLS
INDEX=np.array([cell(i) for i in SITES])+3


def reference_sites(rect,empty):
    if rect.shape!=empty.shape or rect.shape!=(26*PITCH,26*PITCH,3):raise ValueError('空片参考尺寸不符')
    # Rectification handles chip pose. Never explain a scene-wide change as hundreds of drops.
    core=np.s_[3*PITCH:23*PITCH:5,3*PITCH:23*PITCH:5]
    ref_level=np.median(empty[core],axis=(0,1))
    gain=np.median(rect[core],axis=(0,1))/np.maximum(1,ref_level)
    if np.any((gain<.72)|(gain>1.38)):
        raise BackgroundMismatch('当前曝光与空背景不兼容，请在未加样时重采')
    lut=np.clip(np.arange(256)[:,None]*gain,0,255).round().astype('uint8')[:,None,:]
    diff=rect.astype(np.int16)-cv2.LUT(empty,lut)
    sample=diff[3*PITCH:23*PITCH:5,3*PITCH:23*PITCH:5]
    shift=np.median(sample,axis=(0,1)).astype(np.int16)
    if max(abs(shift))>20 or np.mean(np.max(abs(sample-shift),axis=2)>28)>.32:
        raise BackgroundMismatch('空背景与当前照明或装夹不符，请在未加样时重采')
    delta=np.max(abs(diff-shift),axis=2).astype(np.uint8)
    smooth=cv2.GaussianBlur(delta,(3,3),0)
    mask=(smooth>=23).astype('uint8')
    mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((3,3),np.uint8))
    contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    filled=np.zeros_like(mask)
    for contour in contours:
        area=cv2.contourArea(contour)
        if area<.14*PITCH**2:continue
        # An optically visible closed rim can enclose a transparent interior.
        cv2.drawContours(filled,[contour],-1,1,-1)
    _,labels,stats,centers=cv2.connectedComponentsWithStats(filled)
    def tiles(x):return x.reshape(26,PITCH,26,PITCH).transpose(0,2,1,3)[INDEX[:,0],INDEX[:,1]]
    patches=tiles(labels);cover=(patches!=0).mean((1,2));middle=(patches[:,5:-5,5:-5]!=0).mean((1,2))
    interior=tiles(smooth)[:,5:-5,5:-5]
    weak=(interior>9).mean((1,2))
    changed=(interior>=23).mean((1,2))
    # A saturated, featureless reference cannot support a claim that a cell is empty.
    blank_bad=tiles(np.all(empty>245,axis=2)|np.all(empty<9,axis=2)).mean((1,2))
    states={}
    for j,i in enumerate(SITES):
        state=UNKNOWN
        if blank_bad[j]<.6:
            if middle[j]<.06 and cover[j]<.18 and weak[j]<.12:state=CLEAR
            elif cover[j]>=.22 and middle[j]>=.36:
                ids,n=np.unique(patches[j][patches[j]!=0],return_counts=True);k=ids[n.argmax()]
                cy,cx=INDEX[j];x,y=centers[k]
                if max(n)>=.9*n.sum():
                    if i in POOLS:
                        if changed[j]>=.60:state=PRESENT
                    elif (cx*PITCH<=x<(cx+1)*PITCH and cy*PITCH<=y<(cy+1)*PITCH and
                          max(n)/stats[k,cv2.CC_STAT_AREA]>=2/3):state=PRESENT
                    else:state=SPANNING
        states[i]=state
    return {i:states[i] for i in POOLS},{i:v for i,v in states.items() if i not in POOLS}
