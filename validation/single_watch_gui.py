"""Exercise the operator camera controls; do not actuate or infer chip presence."""
import csv
import json
import time
import tkinter as tk
from pathlib import Path

from app_controller import STM32MatrixController


def record_gui(out,avi,roi):
    root=tk.Tk()
    app=STM32MatrixController(root,operator_only=True)
    app._auto_preview_enabled=False  # Isolated fixed-ROI benchmark, not the daily auto-discovery workflow.
    root.title('Camera acceptance | no serial | no actuation')
    root.attributes('-disabled',True)
    app._vision_output_root=out/'detection'
    app._camera_recording_output_path=lambda:avi
    # An unattended check must fail rather than wait in an operator dialog.
    app._offer_raw_only=lambda reason:False
    def until(predicate,seconds,description):
        deadline=time.monotonic()+seconds
        while not predicate():
            root.update()
            if time.monotonic()>deadline:raise RuntimeError('Timeout: '+description+'; '+app.vision_status_var.get())
            time.sleep(.002)

    try:
        app.start_camera()
        until(lambda:app._latest_camera_packet is not None,15,'first camera image')
        app._select_vision_watch()
        native_w,native_h,sw,sh=app._camera_display_geometry
        label=app.camera_label
        x,y,w,h=roi.roi
        for event,a,b in (('<ButtonPress-1>',x,y),('<ButtonRelease-1>',x+w-1,y+h-1)):
            label.event_generate(event,x=round((label.winfo_width()-sw)/2+a*sw/native_w),
                                 y=round((label.winfo_height()-sh)/2+b*sh/native_h))
        if len(app._vision_pixel_regions)!=1:raise RuntimeError('operator ROI drag failed')
        roi=app._vision_pixel_regions[0]
        app._toggle_continuous_detection()
        until(lambda:app._vision_detector is not None and app._vision_detector.completed>0,
              app.MODEL_LOAD_TIMEOUT_S+app.FIRST_MASK_TIMEOUT_S,'first preview mask')
        app.vision_view_var.set('叠加');app._vision_view_changed()
        app.btn_camera_record.invoke()
        until(lambda:app.camera_recording or app._recording_vision is None,
              app.MODEL_LOAD_TIMEOUT_S+app.FIRST_MASK_TIMEOUT_S+15,'linked recording start')
        if not app.camera_recording:raise RuntimeError('Linked recording did not start: '+app.vision_status_var.get())
        detector=app._vision_detector
        assert not app.is_connected and detector is not None and not detector.inspection_enabled
        print('Recording in Tk:',avi.resolve(),flush=True)
        end=time.monotonic()+32
        until(lambda:time.monotonic()>=end,40,'32 seconds of recording')
        app.btn_camera_record.invoke()
        until(lambda:app._recording_vision is None,90,'recording and journals closed')
        sidecar=json.loads(avi.with_suffix('.vision-session.json').read_text(encoding='utf-8'))
        directory=Path(sidecar['detection_directory'])
        if not app._vision_accepting:raise RuntimeError('record stop interrupted continuous detection')
        with (directory/'returns.csv').open(encoding='utf8') as f:
            returned={(int(r['capture_epoch']),int(r['sdk_frame_number']),int(r['host_receive_perf_counter_ns'])):
                      int(r['return_perf_ns']) for r in csv.DictReader(f) if r['region_id']==roi.region_id}
        return (roi,directory,returned,detector.predictor.device,
                detector.error or '; '.join(sidecar['errors']))
    finally:
        app.on_close()
        try:
            if root.winfo_exists():root.mainloop()
        except tk.TclError:
            pass
