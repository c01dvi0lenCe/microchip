"""Run the GUI's whole-field discovery, native G4 ROI tracker and C recorder on original AVI frames."""
import argparse
import json
import time
from pathlib import Path

import cv2

from controllers.contact_trial import attach_avi,write_events
from dmf.vision.auto_detector import AutoMoveDetector
from dmf.vision.contact_trial import ContactTrial
from dmf.vision.contracts import FramePacket,FrameTiming
from dmf.vision.native_inference import NativeTileG4Predictor
from validation.review_ack_arrivals import rows


class ReplayTrial(ContactTrial):
    def observe(self,view,states,field,roster):
        # Preserve real capture intervals. The return delay is measured on this
        # replay machine, not taken from the historical GUI or set to zero.
        received=view[0].packet.timing.receive_perf_counter_ns
        submitted=min(r.submitted_perf_ns for r in view)
        return super().observe(view,states,field,roster,
                               clock=lambda:received+time.perf_counter_ns()-submitted)


def run(video,out,*,e1=False):
    stamps=rows(video.with_suffix('.timestamps.csv'));states=rows(video.with_suffix('.frame_electrodes.csv'))
    journal=rows(video.with_suffix('.electrodes.csv'))
    messages=[e for e in journal if e['sequence']=='44' and e['event'] in ('transaction_requested','applied')]
    if ([e['event'] for e in messages]!=['transaction_requested','applied'] or
            any(json.loads(e['changes'])!={'281':0,'301':1} for e in messages) or
            messages[0]['request_id']!=messages[1]['request_id']):raise ValueError('unexpected task journal')
    end=next(int(e['host_perf_counter_ns']) for e in journal if e['event']=='transaction_requested' and
             int(e['host_perf_counter_ns'])>int(messages[-1]['host_perf_counter_ns']))
    out.mkdir(parents=True,exist_ok=False);trial=None;cursor=0
    worker=AutoMoveDetector(lambda:NativeTileG4Predictor('models/g4_unet'),out/'tracker',clock_policy='replay')
    cap=cv2.VideoCapture(str(video),cv2.CAP_FFMPEG,[cv2.CAP_PROP_N_THREADS,2])
    capture_start=172;observer=None;wall=time.perf_counter_ns();ns=0
    try:
        deadline=time.monotonic()+120
        while not worker.ready:
            if worker.error or time.monotonic()>deadline:raise RuntimeError(worker.error or 'loading timeout')
            time.sleep(.02)
        cap.set(cv2.CAP_PROP_POS_FRAMES,capture_start)
        for i in range(capture_start,len(stamps)):
            s=stamps[i];ns=int(s['host_receive_perf_counter_ns']);sdk=int(s['sdk_frame_number'])
            if ns>=end:break
            ok,im=cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES))!=i+1 or int(s['video_frame_index'])!=i:
                raise RuntimeError('AVI index mismatch')
            if i==194:
                if worker.footprint is None or states[i]['state_status']!='confirmed':raise ValueError('no baseline')
                trial=ReplayTrial(worker.footprint,[(281,301,321)],5,im,scope='paced_by_completion_replay',video=video)
                trial.receipts.emit(dict(event='initial_state',state_known=True,
                                  active_ids=json.loads(states[i]['confirmed_active_ids']),pending_request_ids=[]))
                worker.contact_trial=trial
                if e1:
                    from dmf.vision.e1_session import ObservationStep
                    observer=ObservationStep(worker.footprint,[(281,301,321)],5,out/"e1",
                        epoch=int(s["capture_epoch"]),start_ns=ns,timeout_s=30,
                        clock=lambda:ns+time.perf_counter_ns()-wall,estimates={(281,301,321):trial.geometry[281]})
                    observer.receipts.emit(dict(event="initial_state",state_known=True,
                        active_ids=json.loads(states[i]["confirmed_active_ids"]),pending_request_ids=[]))
                    worker.e1=observer
            while cursor<len(messages) and int(messages[cursor]['host_perf_counter_ns'])<=ns:
                e=messages[cursor];cursor+=1
                trial.receipts.emit(dict(event=e['event'],request_id=e['request_id'],sequence=int(e['sequence']),
                                    changes=json.loads(e['changes']),host_perf_counter_ns=int(e['host_perf_counter_ns'])))
                if observer:
                    observer.receipts.emit(dict(event=e['event'],request_id=e['request_id'],sequence=int(e['sequence']),
                                        changes=json.loads(e['changes']),host_perf_counter_ns=int(e['host_perf_counter_ns'])))
            packet=FramePacket(str(video),i,ns/1e9,'recorded_host_receive',im,FrameTiming(
                sdk,time.monotonic_ns(),ns,capture_epoch=int(s['capture_epoch']),clock_domain='host_monotonic',
                recording_path=str(video)))
            wall=time.perf_counter_ns()
            if not worker.submit(packet):raise RuntimeError(worker.error or 'frame refused')
            deadline=time.monotonic()+90
            while worker.processed_generation<worker.generation:
                if worker.error or time.monotonic()>deadline:raise RuntimeError(worker.error or 'worker timeout')
                time.sleep(.001)
            worker.poll_view()
    finally:
        cap.release();worker.finish();worker.worker.join()
        if observer:observer.close()
    report=trial.close();attach_avi(report,video.with_suffix('.timestamps.csv'))
    write_events(out/'contact-events.csv',report['events'])
    report.update(video=str(video),reference_avi=194,last_avi=i-1,
                  scope='Original AVI, actual logged receipt, native G4 and production recorder; offline returns, not historical live performance')
    if observer:
        report["legacy_events_are_diagnostic_only"]=True
        report["readonly_e1"]=dict(journal="e1/observations.jsonl",registered=False,
            sufficient_contact_validated=False,physical_transport_result=None,control_output=False)
    (out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video',type=Path);parser.add_argument('out',type=Path)
    parser.add_argument("--e1",action="store_true",help="also exercise the GUI's independent shadow observer")
    a=parser.parse_args();run(a.video,a.out,e1=a.e1)
