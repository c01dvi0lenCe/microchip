"""Whole-field bootstrap, then native G4 only around observed moving bodies."""
import json
import math
from dataclasses import replace

import cv2
import numpy as np

from .auto_move import MovingField, locate_field, field_parts, field_chunks, bodies
from .motion_priority import MotionPriority
from .priority_vision import PriorityVisionDetector


class AutoMoveDetector(PriorityVisionDetector):
    auto_move=True
    TRACK_CAPACITY=32
    COHORT_SIZE=6

    def __init__(self,factory,output,*,optical_step_review=None,cooperative_survey=False,**options):
        self.field_state=MovingField()
        self.auto_status='正在加载液滴模型'
        self.footprint=None;self._view=None;self.last_prepared=0
        self.last_check=-math.inf;self.last_scan=-math.inf;self.reference=None
        self.searches=0;self.local_searches=0;self.checks=0;self.capacity_block=False;self.rechecks=[]
        self.last_optical_domain=None;self._rescan=False
        self.processed_generation=0
        self.motion=MotionPriority()
        self.optical_step_review=optical_step_review
        self.contact_trial=None
        self.e1=None
        self.cooperative_survey=cooperative_survey;self._survey=None
        self.service_round=0;self.partial_token=None
        self.scene_count=0;self.whole_scene=True
        super().__init__(factory,output,inspection_enabled=False,same_frame_groups=True,
                         task_period_s=.001,**options)

    def poll_view(self):
        with self.condition:
            view=self._view;self._view=None;return view

    def poll_partial_preview(self):
        """Read-only, unlabelled silhouettes while a large same-frame group is in flight."""
        with self.condition:
            field=self.footprint
            if field is None or not getattr(self,'whole_scene',True) or len(self.regions)<5 or not self.group_parts:return ()
            token=(self.group_generation,len(self.group_parts))
            if token==self.partial_token:return ()
            self.partial_token=token
            ready=tuple(self.group_parts.values());windows=tuple(self.regions.values())
        visible=[]
        for r in ready:
            if not r.data_valid:continue
            parts=list(bodies(r.components,field,r.roi))
            if len(parts)!=1:continue
            a,b,w,h=parts[0]['bbox_xywh']
            for region in windows:
                x,y,rw,rh=region.roi
                if region.region_id!=r.region_id and a<x+rw and x<a+w and b<y+rh and y<b+h:break
            else:visible.append(replace(r,components=(),preview_candidate=parts[0]))
        return tuple(visible)

    def note_partial_preview(self,partial):
        p=partial[0].packet
        self._event('partial_preview',capture=p.capture_identity,detail=json.dumps(dict(
            epoch=p.capture_key[0],ns=p.timing.receive_perf_counter_ns,
            visible=[r.region_id for r in partial],window_ready=False,control_output=False)),packet=p)

    def _clear_field(self):
        self._survey=None
        if self.footprint is not None and self.optical_step_review is not None:self.optical_step_review.invalid=True
        self.motion=MotionPriority()
        self.field_state.tracks.clear();self.field_state.field=None;self.footprint=None
        self.reference=None;self.capacity_block=False;self.rechecks.clear()
        self.update_regions(())
        with self.condition:self._view=None

    def _survey_image(self,image):
        x,y,w,h=self.footprint.roi
        return cv2.resize(image[y:y+h,x:x+w],(224,224),interpolation=cv2.INTER_AREA)

    def _new_activity(self,thumb):
        if self.reference is None:return []
        # Only a trigger to repeat G4 discovery, never a segmentation or an ID.
        change=np.uint8(np.max(cv2.absdiff(thumb,self.reference),axis=2)>36)
        x,y,w,h=self.footprint.roi;sx,sy=224/w,224/h
        for t in self.field_state.tracks.values():
            l,b,bw,bh=t.region.roi
            cv2.rectangle(change,(int((l-x)*sx)-2,int((b-y)*sy)-2),
                          (math.ceil((l+bw-x)*sx)+2,math.ceil((b+bh-y)*sy)+2),0,-1)
        cs,_=cv2.findContours(change,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        points=[]
        for c in cs:
            if .11<cv2.contourArea(c)/(sx*sy*self.footprint.pitch**2)<4:
                l,t,a,b=cv2.boundingRect(c);xy=(x+(l+a/2)/sx,y+(t+b/2)/sy)
                if self.footprint.on_array(xy):points.append(xy)
        return points

    def _queue_check(self,xy,anonymous):
        if any(math.dist(q,xy)<.7*self.footprint.pitch for q,_ in self.rechecks):return
        if len(self.rechecks)<self.MAX_REGIONS*2:self.rechecks.append((xy,anonymous))

    def _begin_survey(self,packet,box,anonymous,whole):
        if self._survey is None:
            gen=field_chunks(packet.image_bgr,box,self.predictor,
                             lambda:self.stopping.is_set() or self.finishing.is_set())
            self._survey=(gen,packet,self.footprint,box,anonymous,whole)

    def _survey_tile(self):
        if self._survey is None:return
        gen,p,field,box,anonymous,whole=self._survey
        latest=self.latest[0] if self.latest else None
        if (field is not self.footprint or latest is None or latest.capture_key[0]!=p.capture_key[0]
                or latest.video_id!=p.video_id or latest.image_bgr.shape!=p.image_bgr.shape):
            self._survey=None;self._rescan=True;return
        try:next(gen)
        except StopIteration as done:
            self._survey=None
            if done.value is None:return
            self.capacity_block=not self.field_state.discover(done.value,self.TRACK_CAPACITY,roi=box,anonymous=anonymous)
            if whole:self.reference=self._survey_image(p.image_bgr)
            self._event("survey_complete",capture=p.capture_identity,detail=json.dumps(dict(
                epoch=p.capture_key[0],whole=whole,discovery_only=True)),packet=p)

    def _prepare_work(self):
        if getattr(self,"_survey",None) and not self.field_state.tracks:
            self._survey_tile()
        with self.condition:
            if self.jobs or self.latest is None or self.finishing.is_set():return
            packet,_,generation=self.latest
            if generation==self.last_prepared:return
            self.last_prepared=generation
        timing=packet.timing
        domain=(packet.video_id,packet.image_bgr.shape,getattr(timing,'sensor_offset_x',None),
                getattr(timing,'sensor_offset_y',None),packet.timestamp_clock_domain)
        if domain!=self.last_optical_domain:
            self._clear_field();self.last_check=self.last_scan=-math.inf
            self.last_optical_domain=domain
        now=packet.timestamp_s
        if now-self.last_check>=1.:
            self.last_check=now;self.checks+=1
            f=locate_field(packet.image_bgr)
            observer=getattr(self,"e1",None)
            if observer is not None:observer.check_field(f)
            if f is None:
                self._clear_field();self.auto_status='未可靠定位芯片，等待清晰画面'
                self._event('field_not_located',capture=packet.capture_identity,packet=packet);return
            if self.footprint is None or max(math.dist(a,b) for a,b in zip(f.corners,self.footprint.corners))>.45*f.pitch:
                self._clear_field();self.footprint=self.field_state.field=f;self._rescan=True
            thumb=self._survey_image(packet.image_bgr)
            if self.capacity_block and now-self.last_scan>=3.:self._rescan=True
            if not self._rescan:
                for xy in self._new_activity(thumb):self._queue_check(xy,False)
                if not self.field_state.tracks and not self.rechecks and now-self.last_scan>=8.:self._rescan=True
            self.reference=thumb
        if self.footprint is None:return
        incremental=self.cooperative_survey or getattr(self,"e1",None) is not None
        if self._rescan and not self._survey:
            self.auto_status='已定位芯片，正在整片查找液滴'
            field=self.footprint;self.last_scan=now;self.searches+=1;self._rescan=False
            if incremental:self._begin_survey(packet,field.roi,False,True)
            else:
                parts=field_parts(packet.image_bgr,field.roi,self.predictor,
                    lambda:self.stopping.is_set() or self.finishing.is_set())
                if parts is None:return
                with self.condition:
                    latest=self.latest[0] if self.latest else None
                    if latest is None or (latest.video_id,latest.capture_key[0],latest.image_bgr.shape)!=(
                            packet.video_id,packet.capture_key[0],packet.image_bgr.shape):
                        self._rescan=True;return
                self.capacity_block=not self.field_state.discover(parts,self.TRACK_CAPACITY)
                self.reference=self._survey_image(packet.image_bgr)
            self._event('field_search',capture=packet.capture_identity,detail=json.dumps(dict(
                epoch=packet.capture_key[0],corners=field.corners,pitch=field.pitch,
                tracks=list(self.field_state.tracks),capacity_block=self.capacity_block)),packet=packet)
        elif self.rechecks and not self.capacity_block and not self._survey:
            # One local probe per new frame; active tracks do not wait for a full rescan.
            xy,anonymous=self.rechecks.pop(0);field=self.footprint
            points=[xy]
            if anonymous:
                adjacent=[q for q in self.rechecks if q[1] and math.dist(q[0],xy)<2.5*field.pitch]
                points.extend(q[0] for q in adjacent)
                self.rechecks=[q for q in self.rechecks if q not in adjacent]
            # Two former one-droplet boxes can each clip a shared silhouette.
            # Inspect their union once, without attributing the shape to either prior ID.
            l,t,w,h=field.roi;span=(4.0 if anonymous else 3.15)*field.pitch
            xs,ys=zip(*points)
            bw,bh=min(w,math.ceil(max(xs)-min(xs)+span)),min(h,math.ceil(max(ys)-min(ys)+span))
            box=(round(max(l,min((min(xs)+max(xs)-bw)/2,l+w-bw))),
                 round(max(t,min((min(ys)+max(ys)-bh)/2,t+h-bh))),bw,bh)
            self.local_searches+=1
            if incremental:self._begin_survey(packet,box,anonymous,False)
            else:
                parts=field_parts(packet.image_bgr,box,self.predictor,
                    lambda:self.stopping.is_set() or self.finishing.is_set())
                if parts is None:return
                self.capacity_block=not self.field_state.discover(parts,self.TRACK_CAPACITY,roi=box,anonymous=anonymous)
        tracks=self.field_state.tracks
        self.motion.inspect(packet,tracks)
        contact=self.contact_trial
        e1=getattr(self,"e1",None)
        preferred=(e1.priority_ids if e1 is not None else ()) or (contact.priority_ids if contact is not None else ())
        regs=tuple(tracks[k].region for k in self.motion.select(tracks,self.MAX_REGIONS,self.COHORT_SIZE,preferred))
        if e1 is not None:
            regs=tuple(e1.task_region(r,packet.image_bgr.shape) for r in regs)
        self.scene_count=len(tracks)
        self.whole_scene=not self.capacity_block and len(regs)==len(tracks)
        if tuple(self.regions.values())!=regs:
            with self.condition:
                # No job has started on this frame. A worker-planned window
                # may read it; a GUI edit during in-flight work still may not.
                if self.update_regions(regs) and self.generation==generation and not self.jobs:
                    self.source_floor_generation=generation
                    for r in regs:self.min_generation[r.region_id]=generation
        if self.capacity_block:self.auto_status='候选超出容量，仅复核已有编号' if regs else '候选超出容量，无法建立全片跟踪'
        elif not regs:self.auto_status='芯片已定位，等待可独立跟踪的液滴'
        elif self.auto_status.startswith('已定位芯片'):self.auto_status=f'发现 {len(regs)} 个候选，局部复核中'

    def _choose(self):
        if not self.jobs and self.latest is not None and self.last_prepared!=self.latest[2]:return None
        previous=self.group_generation
        job=super()._choose()
        if job is None and self.latest is not None and not self.jobs:
            self.processed_generation=max(self.processed_generation,self.latest[2])
        if job is not None and previous!=self.group_generation:
            if len(self.jobs)>=5:
                items=list(self.jobs.items());offset=self.service_round%len(items)
                ordered=items[offset:]+items[:offset]
                if not self.motion.overloaded:
                    ordered.sort(key=lambda item:item[0] not in self.motion.active)
                self.jobs=dict(ordered);self.service_round+=1
                job=next(iter(self.jobs.values()))
            p=job.packet
            self._event('auto_group',capture=p.capture_identity,detail=json.dumps(dict(
                epoch=p.capture_key[0],ns=getattr(p.timing,'receive_perf_counter_ns',None),
                ids=list(self.regions),motion_priority=self.motion.active,priority_overload=self.motion.overloaded,
                scene_count=self.scene_count,scene_complete=self.whole_scene)),packet=p)
        return job

    def _finish(self,job,error=''):
        super()._finish(job,error)
        group=super().poll_group()
        if not group:return
        import time
        before=time.perf_counter_ns()
        view,states=self.field_state.follow(group,quiet_since=self.motion.quiet_since)
        follow_ns=time.perf_counter_ns()-before
        view=tuple(replace(r,preview_candidate=self.field_state.preview_candidates.get(r.region_id),
                           scene_complete=self.whole_scene,scene_count=self.scene_count,
                           motion_priority=r.region_id in self.motion.active and not self.motion.overloaded) for r in view)
        p=group[0].packet
        observer=getattr(self,"e1",None)
        if observer is not None:
            try:observer.observe(view,states,self.footprint,dict(self.field_state.tracks),
                    overload=self.capacity_block or self.motion.overloaded,follow_ns=follow_ns)
            except Exception as exc:observer.pause("observer_error: "+str(exc))
        contact=self.contact_trial
        if contact is not None:
            try:
                if self.capacity_block or self.motion.overloaded:
                    with contact.lock:contact.windows.clear()
                else:
                    for event in contact.observe(view,states,self.footprint,self.field_state.tracks):
                        self._event(event['event'],capture=p.capture_identity,detail=json.dumps(event),packet=p)
            except Exception as exc:
                with contact.lock:contact.fail('C 记录已停止：'+str(exc))
        if self.optical_step_review is not None and (self.capacity_block or self.motion.overloaded):
            self.optical_step_review.windows.clear()
        elif self.optical_step_review is not None:
            for proposal in self.optical_step_review.observe(view,states,self.footprint):
                self._event('optical_would_advance',capture=p.capture_identity,detail=json.dumps(proposal),packet=p)
        self._event('move_observation',capture=p.capture_identity,detail=json.dumps(dict(
            epoch=p.capture_key[0],ns=getattr(p.timing,'receive_perf_counter_ns',None),states=states,
            centers={r.region_id:r.components[0]['centroid_px'] if r.components else None for r in view},
            tentative_centers={r.region_id:r.preview_candidate['centroid_px'] for r in view if r.preview_candidate},
            control_output=False)),packet=p)
        positions={k:t.xy for k,t in self.field_state.tracks.items()}
        for k,t in list(self.field_state.tracks.items()):
            if t.missed>=5:
                near=any(j!=k and math.dist(t.xy,xy)<2.2*self.footprint.pitch for j,xy in positions.items())
                self._queue_check(t.xy,near or t.anonymous)
                del self.field_state.tracks[k]
        self.auto_status=f'局部跟踪 {sum(s=="following" for s in states.values())} 滴'
        if not self.whole_scene:self.auto_status+=f'｜分组观察，场内 {self.scene_count} 个候选'
        if any(s!='following' for s in states.values()):self.auto_status+='｜部分身份待复核'
        if 'unassociated' in states.values():self.auto_status+='｜可见轮廓不继承原身份'
        with self.condition:
            self._view=(view,states);self.processed_generation=max(self.processed_generation,job.generation)
        # No background tile in front of an already pending, newer task frame.
        if getattr(self,"_survey",None) and self.generation==job.generation:self._survey_tile()
