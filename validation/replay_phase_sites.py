"""Compare site evidence on the selected videos with distinct original SDK samples."""
import argparse
import json
from pathlib import Path
from time import perf_counter_ns as clock

import numpy as np
from dmf.vision.bench_g4_sites import segment_sites,phase_measure
from dmf.vision.native_inference import NativeTileG4Predictor
from dmf.vision.live_array_sites import rectify,measure,PRESENT,Window
from dmf.vision.phase_sites import PhaseSites
from .phase_video_cases import read_case,decoded


def replay(root,name,predictor,count):
    case,rows=read_case(root,name,count)
    targets=set(case['targets'].values())
    gate=PhaseSites();old=Window();record=[]
    for row,image in decoded(case,rows):
        values={}
        for mode in ('old','new') if row['avi']%2 else ('new','old'):
            t=clock();rect,H=rectify(image,with_transform=True)
            ap=measure(rect,(*range(1,401),*range(401,417,2)))
            if mode=='old':
                _,s,_=segment_sites(rect,predictor,appearance=ap,image=image,transform=H,deadline=t+180_000_000)
                for i in case['excluded']:s.pop(i,None)
                elapsed=clock()-t
                old.add('review',row['epoch'],row['sdk'],row['received_ns'],row['received_ns']+elapsed,s)
                ready={i for i,v in old.stable().items() if v==PRESENT}
            else:
                _,s,hint,skip=phase_measure(rect,image,H,predictor,ap,targets=targets,frame=row['sdk'],deadline=t+180_000_000)
                for i in case['excluded']:s.pop(i,None);hint.pop(i,None)
                elapsed=clock()-t
                now=row['received_ns']+elapsed
                gate.add('review',row['epoch'],targets,row['sdk'],row['received_ns'],now,case['anchor'],
                         {i:s[i] for i in targets-skip},hint)
                ready=gate.ready_sites('review',row['epoch'],now)
            values[mode]=dict(ms=round(elapsed/1e6,2),states={i:s[i] for i in sorted(targets)},
                              present=sorted(i for i in targets if s[i]==PRESENT),
                              confirmed=sorted(targets&ready),pending=sorted(targets-ready))
        record.append(dict(**row,**values))
    return dict(case=case,targets=sorted(targets),frames=record,metrics={
        mode:dict(p95_ms=round(float(np.percentile([r[mode]['ms'] for r in record],95)),2),
                  max_confirmed=max(len(r[mode]['confirmed']) for r in record),
                  complete_windows=sum(not r[mode]['pending'] for r in record)) for mode in ('old','new')})


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('reference',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--model',default='models/g4_unet');p.add_argument('--count',type=int,default=16)
    a=p.parse_args()
    model=NativeTileG4Predictor(a.model)
    model.predict_batch([np.zeros((512,512,3),np.uint8)])
    result={name:replay(a.reference,name,model,a.count) for name in ('CSE','ZJU')}
    a.output.parent.mkdir(parents=True,exist_ok=True)
    with a.output.open('x',encoding='utf8') as f:json.dump(result,f,ensure_ascii=False,indent=2)
    print({k:v['metrics'] for k,v in result.items()})
