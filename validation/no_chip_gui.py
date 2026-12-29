"""Exercise the actual daily Tk recording path on an empty stage. No serial or electrode commands."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import time
import tkinter as tk

from app_controller import STM32MatrixController
from scripts.check_recording_continuity import inspect_recording


def run(out):
    out=out.resolve();out.mkdir(parents=True,exist_ok=False);avi=out/'no_chip.avi'
    root=tk.Tk();root.withdraw()
    app=STM32MatrixController(root,operator_only=True)
    app._vision_output_root=out/'preview';app._camera_recording_output_path=lambda:avi
    app._offer_raw_only=lambda reason:False
    def wait(check,seconds):
        limit=time.monotonic()+seconds
        while not check():
            root.update();time.sleep(.005)
            if time.monotonic()>limit:raise RuntimeError('timeout: '+app.vision_status_var.get())
    try:
        app.start_camera()
        wait(lambda:app._vision_detector and app._vision_detector.ready,90)
        if app.is_connected:raise RuntimeError('unexpected serial connection')
        app.btn_camera_record.invoke()
        wait(lambda:app.camera_recording,15)
        until=time.monotonic()+32;wait(lambda:time.monotonic()>=until,36)
        app.btn_camera_record.invoke()
        wait(lambda:not app.camera_recording and app._recording_vision is None,60)
        if not app._vision_accepting:raise ValueError('preview stopped with recording')
    finally:
        app.on_close()
        try:
            if root.winfo_exists():root.mainloop()
        except tk.TclError:pass
    timing=inspect_recording(avi)
    data=json.loads(avi.with_suffix('.vision-session.json').read_text(encoding='utf8'))
    ok=(timing['outcome']=='pass' and data['status']=='saved' and not data['control_output']
        and data['summary']['journaled_masks_on_avi']==0 and not data.get('shadow_step',{}).get('proposal')
        and timing['avi']['decoded_size']==(5472,3648) and abs(timing['capture']['actual_fps']-8)<=.4)
    report=dict(pass_no_chip=ok,scope='real camera and Tk; no chip or serial',timing=timing,vision=data)
    (out/'review.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
    print(out,ok,timing['saved']['actual_fps'],timing['counts'],flush=True)
    return ok


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out',type=Path,default=Path('results/camera_acceptance')/
                   datetime.now().strftime('gui_no_chip_%Y%m%d_%H%M%S'))
    raise SystemExit(not run(p.parse_args().out))
