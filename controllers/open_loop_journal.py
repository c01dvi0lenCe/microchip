"""Per-session command provenance using the existing nonblocking CSV writer."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import uuid

from dmf.recording import AsyncCsvLog, EVENT_FIELDS, clock_stamp, event_row
from .zju_global import GlobalPlan


class OpenLoopJournal:
    def __init__(self, root, plan, settings, *, simulation, stream):
        self.output = Path(root)/(datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:8])
        self.output.mkdir(parents=True, exist_ok=False)
        self.stream = stream
        self.simulation = bool(simulation)
        self.closed = False
        self.manifest = dict(schema='dmf_open_loop_session_v1', control_mode='timed_open_loop',
            simulation=self.simulation, vision_used_for_advancement=False,
            physical_transport_verified=False, physical_isolation_verified=False,
            timestamp_domain='host_monotonic_not_camera_exposure',
            settings=settings, routes={k:list(v) for k,v in plan.routes.items()},
            hold_ids=sorted(plan.hold_ids), startup_clear_ids=sorted(plan.startup_clear_ids),
            global_frames=plan.length,
            status='running', completion_means='command_sequence_only_not_droplet_arrival')
        files=[Path(__file__),Path(__file__).with_name('open_loop_sequence.py'),
               Path(__file__).with_name('open_loop_controller.py'),
               Path(__file__).with_name('open_loop_manual.py'),
               Path(__file__).with_name('open_loop_manual_controller.py'),
               Path(__file__).with_name('timed_mixing_controller.py')]
        if isinstance(plan,GlobalPlan):
            self.manifest['control_mode']='manual_global_open_loop' if settings.get('manual',True) else 'timed_global_open_loop'
            plan.export_frames(self.output/({'自由布局':'layout_frames.csv','CSE':'cse_frames.csv'}.get(settings.get('pattern'),'zju_frames.csv')))
            if settings.get('pattern'):files.append(Path(__file__).with_name('cse_simulation.py'))
            files.append(Path(__file__).with_name('zju_global.py'))
            files.append(Path(__file__).with_name('zju_checkpoint.py'))
            files.append(Path(__file__).with_name('zju_refill.py'))
            files.append(Path(__file__).with_name('zju_live_phase.py'))
            files.extend([Path(__file__).with_name('live_letter_preview.py'),
                          Path(__file__).resolve().parents[1]/'dmf/vision/live_array_sites.py'])
        if settings.get('visual_execution'):
            self.manifest.update(control_mode='vision_gated_global',vision_used_for_advancement=True,
                completion_means='terminal_targets_optically_confirmed_not_independent_ground_truth')
            files.extend((Path(__file__).with_name('visual_execution.py'),
                          Path(__file__).resolve().parents[1]/'dmf/vision/phase_body_contact.py'))
        self.manifest['source_sha256']={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        logs={'events':(self.output/'electrode_events.csv',EVENT_FIELDS),
            'steps':(self.output/'steps.csv',('event','host_monotonic_ns','host_perf_counter_ns',
                'host_utc_ns','phase','active_ids','positions','confirmed_at_monotonic_s')),
            'manual':(self.output/'manual_commands.csv',('event','host_monotonic_ns',
                'host_perf_counter_ns','host_utc_ns','intent_id','changes','phase',
                'sequence','reason','confirmed_at_monotonic_s'))}
        if isinstance(plan,GlobalPlan):
            logs['vision']=(self.output/'实时位置核对.csv',('phase','phase_anchor_ns','sdk_epoch','sdk_frame',
                'receive_perf_ns','evaluated_perf_ns','observed_positions','stable_positions','body_contact_rule','body_contact'))
        if settings.get('visual_execution'):
            logs['decisions']=(self.output/'视觉切拍.csv',('decision','phase','anchor_ns','domain','frame',
                'evaluated_ns','valid_until_ns','evidence','reason'))
        self.log=AsyncCsvLog(logs)
        self.listener=lambda event:self.log.append('events',event_row(event))
        try:
            self.stream.subscribe(self.listener)
            self._write_manifest()
            if self.log.error:
                raise OSError(self.log.error)
        except Exception:
            self.stream.unsubscribe(self.listener)
            self.log.close()
            raise

    @property
    def error(self):
        return self.log.error

    def _write_manifest(self):
        target=self.output/'manifest.json'
        tmp=target.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.manifest,ensure_ascii=False,indent=2),encoding='utf-8')
        tmp.replace(target)

    def step(self,event,phase,active,positions,at=''):
        self.log.append('steps',dict(event=event,**clock_stamp(),phase=phase,
            active_ids=json.dumps(sorted(active)),positions=json.dumps(positions,ensure_ascii=False),
            confirmed_at_monotonic_s=at))

    def finish(self,status,active):
        if self.closed:return
        self.closed=True
        self.stream.unsubscribe(self.listener)
        self.log.close()
        self.manifest.update(status=status,last_commanded_active_ids=sorted(active),
            log_error=self.log.error,ended_stamp=clock_stamp(),written_rows=dict(self.log.counts))
        self._write_manifest()

    def manual(self,event,intent_id,changes,phase,*,sequence='',reason='',at=''):
        self.log.append('manual',dict(event=event,**clock_stamp(),intent_id=intent_id,
            changes=json.dumps(changes,sort_keys=True),phase=phase,sequence=sequence,
            reason=reason,confirmed_at_monotonic_s=at))

    def visual_decision(self,decision,phase,anchor,domain,evidence,*,frame='',expires='',reason=''):
        self.log.append('decisions',dict(decision=decision,phase=phase,anchor_ns=anchor,domain=json.dumps(domain),
            frame=frame,evaluated_ns=clock_stamp()['host_perf_counter_ns'],valid_until_ns=expires,
            evidence=json.dumps(evidence,ensure_ascii=False),reason=reason))

    def visual_positions(self,phase,anchor,epoch,frame,ns,now,sites,stable,body=None):
        if not self.closed:
            from dmf.vision.phase_body_contact import RULE
            self.log.append('vision',dict(phase=phase,phase_anchor_ns=anchor,sdk_epoch=epoch,sdk_frame=frame,
                receive_perf_ns=ns,evaluated_perf_ns=now,observed_positions=json.dumps(sites,ensure_ascii=False),
                stable_positions=json.dumps(stable,ensure_ascii=False),body_contact_rule=RULE,
                body_contact=json.dumps(body or {},ensure_ascii=False,separators=(',',':'))))
