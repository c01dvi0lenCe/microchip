"""Live/replay observation of ONE transport step. No camera, serial or actuator ownership."""
import hashlib
import csv
import json
import math
import queue
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np

from .auto_move import locate_field
from .contact_geometry import component_pixels, validate_routes
from .contact_trial import ContactReceipts
from .design_registration import evaluate_registration, file_hash
from .image_io import read_image, write_image
from .registered_evidence import RegisteredFootprint
from .shadow_barrier import Contact, Evidence, Frame, ShadowBarrier, Step
from .shadow_step import CoreGrid
from .task_regions import TaskBinding
from .single_transport import SingleStepSeries, TransportGeometry


def classify(px, min_patch):
    if px is None or min_patch is None:
        return Contact.UNCERTAIN
    if not px.c_outer:
        return Contact.NONE
    if px.on_b and px.c_front_patch >= min_patch:
        return Contact.SUFFICIENT
    return Contact.UNCERTAIN


def load_profile(path, packet, field, device, model_sha256=None):
    """Optional *accepted* apparatus bundle, not a template or a copper estimate."""
    path=Path(path)
    cfg=json.loads(path.read_text(encoding="utf8"))
    if cfg["schema"]!="dmf_e1_profile_v1":
        raise ValueError("不支持的 E1 配置")
    def asset(name):
        p=path.parent/cfg[name]["path"]
        if file_hash(p)!=cfg[name]["sha256"]:
            raise ValueError(name+" 哈希不符")
        return p
    def data(name):
        return json.loads(asset(name).read_text(encoding="utf8"))
    m=data("manifest"); cond=dict(cfg["current_conditions"])
    roi=cond["roi"]; h,w=packet.image_bgr.shape[:2]; t=packet.timing
    if (cond["acquisition_id"]!=packet.video_id or cond["resolution"]!=[w,h]
            or roi!=[t.sensor_offset_x,t.sensor_offset_y,w,h] or
            not device.get("serial_number") or cond["camera_serial"]!=device["serial_number"] or
            device.get("PixelFormat") is None or str(cond["pixel_format"])!=str(device["PixelFormat"])):
        raise ValueError("参考图采集域、相机序号、像素格式或裁剪与当前帧不符")
    ref=asset("reference"); design=asset("design")
    bind=TaskBinding.load(design,asset("manifest"),ref,cond)
    approved=json.loads((Path(__file__).resolve().parents[2]/"configs/electrode_design_fbc6_3.json").read_text(encoding="utf8"))
    design_data=json.loads(design.read_text(encoding="utf8"))
    if design_data.get("source_sha256")!=approved["source_sha256"]:
        raise ValueError("Gerber 源文件与已确认芯片不一致")
    checks=data("checkpoints")
    if (checks["image_sha256"]!=file_hash(ref) or checks["design_map_sha256"]!=file_hash(design)
            or checks.get("simulation") is not False or checks.get("use_scope")!="final_apparatus"
            or not checks.get("evaluation_freeze")):
        raise ValueError("缺少与本图绑定的独立检查点")
    catalog={e["control_id"]:e["polygon_map_mm"] for e in design_data["electrodes"]}
    for pt in checks["points"]:
        vertices=catalog[pt["control_id"]];i=pt["vertex_index"]
        if not 0<=i<len(vertices) or not np.allclose(vertices[i],pt["map_mm"],atol=1e-6,rtol=0):
            raise ValueError("核对点不在对应的 Gerber 顶点上")
    review=evaluate_registration(checks)
    if (review["status"]!="checked_design_consistency" or
            not np.allclose(review["image_to_design_mm"],m["image_to_design_mm"],rtol=1e-9,atol=1e-9)):
        raise ValueError("需要冻结拟合及至少12个独立检查点，且变换必须一致")
    measured=m["acceptance"]["measured_px"]
    for k in ("max_px","p95_px","rmse_px"):
        if not np.isclose(review[k],measured[k],rtol=1e-5,atol=1e-5):
            raise ValueError("检查点不能复现配准误差："+k)
    ref_field=locate_field(read_image(ref,cv2.IMREAD_COLOR))
    if ref_field is None or max(math.dist(a,b) for a,b in zip(ref_field.corners,field.corners))>m["acceptance"]["thresholds_px"]["max_px"]:
        raise ValueError("当前芯片位置与已检查参考图不符，不能复用变换")
    def registered(radius):
        geometry=RegisteredFootprint(bind,capture_epoch=packet.capture_key[0],uncertainty_px=radius)
        geometry.transport=TransportGeometry(bind.polygons_px,bind.image_size,m["image_to_design_mm"],
            {e["control_id"]:e["center_map_mm"] for e in design_data["electrodes"]})
        geometry.reference_corners=ref_field.corners
        geometry.max_drift=m["acceptance"]["thresholds_px"]["max_px"]
        return geometry
    if not cfg.get("development") and not cfg.get("independent"):
        # Collection mode: measured registration error plus nearest-pixel
        # rasterization radius. Unknown G4 boundary error forbids decisions.
        radius=math.ceil(float(review["max_px"])+math.sqrt(.5))
        return registered(radius),None,"geometry_only:"+file_hash(path)
    dev=data("development"); test=data("independent")
    if (not dev["reviewer"] or not test["reviewer"] or not dev["videos"] or not test["videos"]
            or set(dev["videos"]) & set(test["videos"]) or test["passed"] is not True
            or test["rule_sha256"]!=cfg["development"]["sha256"]
            or dev["registration_sha256"]!=bind.manifest_sha256 or not model_sha256
            or dev["weights_sha256"]!=model_sha256):
        raise ValueError("缺少冻结开发规则及独立验证")
    radius=dev["uncertainty_px"]; minimum=dev["min_connected_front_px"]
    seg=dev["segmentation_error_px"]
    if (not isinstance(seg,(int,float)) or not math.isfinite(seg) or seg<0 or
            type(radius)!=int or radius<math.ceil(review["max_px"]+seg+math.sqrt(.5)) or
            type(minimum)!=int or minimum<2):
        raise ValueError("误差带或接触规则不合法")
    return registered(radius),minimum,file_hash(path)


class SessionLog:
    """Bounded asynchronous journal. A write fault/overflow invalidates the session."""
    def __init__(self, directory):
        self.path=Path(directory)
        self.path.mkdir(parents=True,exist_ok=False)
        self.q=queue.Queue(maxsize=64); self.error=""; self.closed=False
        self.worker=threading.Thread(target=self._write,daemon=True)
        self.worker.start()

    def put(self,row,masks=()):
        if self.closed or self.error:
            return
        try:self.q.put_nowait((row,masks))
        except queue.Full:self.error="journal_overflow"

    def _write(self):
        spatial=None;writer=None
        try:
            with (self.path/"observations.jsonl").open("x",encoding="utf8") as f:
                while True:
                    item=self.q.get()
                    if item is None:break
                    row,masks=item
                    if row["kind"]=="single_frame":
                        record=row["data"]
                        if not writer:
                            spatial=(self.path/"single_frames.csv").open("x",newline="",encoding="utf-8-sig")
                            writer=csv.DictWriter(spatial,fieldnames=list(record));writer.writeheader()
                        writer.writerow(record);spatial.flush()
                    for entry,mask in masks:
                        if not write_image(self.path/entry["mask"],mask):raise OSError("E1 mask write failed")
                        entry["mask_sha256"]=hashlib.sha256(mask.tobytes()).hexdigest()
                    f.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+"\n")
                    f.flush()
                if self.error:f.write(json.dumps(dict(kind="invalid",reason=self.error))+"\n")
        except Exception as exc:
            self.error=str(exc)
        finally:
            if spatial:spatial.close()

    def close(self):
        if self.closed:return
        self.closed=True
        while self.worker.is_alive():
            try:self.q.put(None,timeout=.05);break
            except queue.Full:pass
        self.worker.join()


def halo(cells):
    result=set(cells)
    for cell in cells:
        if 1<=cell<=400:
            r,c=divmod(cell-1,20)
            result.update(1+20*i+j for i in range(max(0,r-1),min(20,r+2))
                          for j in range(max(0,c-1),min(20,c+2)))
    return frozenset(result)


def overlaps(a,b):
    (x,y),p=a;(u,v),q=b
    l,t=max(x,u),max(y,v)
    r,e=min(x+p.shape[1],u+q.shape[1]),min(y+p.shape[0],v+q.shape[0])
    return r>l and e>t and bool(np.any(p[t-y:e-y,l-x:r-x] & q[t-v:e-v,l-u:r-u]))


def competing_fragment(observation,body,previous):
    x,y,_,_=observation.roi
    origin,chosen=body;l,t=origin-[x,y]
    rest=observation.mask!=0
    rest[t:t+chosen.shape[0],l:l+chosen.shape[1]] &= ~chosen
    return overlaps(((x,y),rest),previous)


class ObservationStep:
    def __init__(self, field, routes, count, directory, *, epoch, start_ns, timeout_s,
                 geometry=None,min_patch=None,rule="unregistered",clock=time.perf_counter_ns,estimates=None,policy="B"):
        validate_routes(routes)
        if not len(routes)<=count<=32 or not math.isfinite(timeout_s) or timeout_s<=0:
            raise ValueError("非法场内滴数或截止时间")
        self.routes=tuple(map(tuple,routes));self.count=count;self.field=field;self.grid=CoreGrid(field.corners)
        self.geometry=geometry;self.min_patch=min_patch;self.rule=rule;self.clock=clock
        self.estimates=estimates or {};self.domain=None;self.segment=None
        self.context=uuid4().hex;self.epoch=epoch;self.start=start_ns;self.end=start_ns+int(timeout_s*1e9)
        self.policy=policy
        self.single=SingleStepSeries(self.context,"unbound",self.routes[0],epoch,policy=policy) if count==1 else None
        self.single_row=None
        self.receipts=ContactReceipts(routes);self.baseline_breaks=None
        self.log=SessionLog(directory);self.lock=threading.RLock();self.closed=False
        self.gate=None;self.objects={};self.last_masks={};self.anchors={};self.blocked=""
        self.quarantine={};self.good_ns={}
        self.rows=[];self.reason="awaiting_source_baseline";self.frames=0;self.last_frame=None
        self.stop_clock=threading.Event();self.watchdog=None
        self.last_ns=None;self.last_age=None;self.valid_counts={};self.event_idx=0
        self.log.put(dict(kind="start",context=self.context,routes=self.routes,scene_count=count,
                          capture_epoch=epoch,start_ns=start_ns,deadline_ns=self.end,
                          registration=geometry.binding.manifest_sha256 if geometry else None,rule=rule,
                          single_rules=asdict(self.single.rules) if self.single else None,selected_policy=policy,
                          control_output=False))

    def receive_electrode_event(self,event):
        self.receipts.emit(event)
        if self.single and event["event"] in ("transaction_requested","applied","transaction_failed","state_unknown"):
            self.log.put(dict(kind="observed_manual_transaction",context=self.context,
                last_processed_source=self.last_frame,receipt=event,control_output=False))

    def _single_events(self,old,new,reason,now_ns):
        flags={"b_candidate":"BSpatialCandidate","c_nominal_candidate":"CNominalCandidate",
               "b_confirmed":"BArrived","c_confirmed":"CContactConfirmed","switch_b":"WouldSwitchB","switch_c":"WouldSwitchC"}
        if new and new["c_first"]:flags["c_first"]="CFirstSufficientObservation"
        for key,label in flags.items():
            before=bool(old and old[key]) if key!="c_first" else False
            after=bool(new and new[key])
            if before!=after:
                stamp=new or old
                self.log.put(dict(kind="single_event",event=label if after else label+"Revoked",id=stamp["id"],
                    context=self.context,epoch=stamp["epoch"],sdk=stamp["sdk"],receive_ns=stamp["receive_ns"],
                    decision_ns=now_ns,reason=reason,control_output=False))

    def _invalidate_single(self,reason):
        if self.single:
            self._single_events(self.single_row,None,reason,self.clock())
            self.single.invalidate();self.single_row=None

    def _single_frame(self,p,sample,contact,px,in_step,safe,reason,done):
        ep,sdk=p.capture_key;ns=p.timing.receive_perf_counter_ns
        if getattr(p.timing,"capture_frame_id",None) is None:
            sample=px=None;contact=Contact.UNCERTAIN;safe=False;reason="missing_original_sdk"
        result=self.single.observe(sdk,ns,done,sample,contact,px.possible_occupancy if px and sample else None,
            in_step=in_step,safe=safe,why=reason)
        result.update(recording=p.timing.recording_path,device_ticks=getattr(p.timing,"device_ticks_raw",None),
            registration=self.geometry.binding.manifest_sha256 if self.geometry else None,c_rule=self.rule,
            c_nominal_candidate=bool(px.on_b and px.c_nominal) if px and result["valid"] else None,
            c_front_px=px.c_front_patch if px and result["valid"] else None,
            B_applied=in_step,safety_ok=safe,
            occupied=sorted(px.occupied) if px and result["valid"] else None,
            possible=sorted(px.possible_occupancy) if px and result["valid"] else None)
        self._single_events(self.single_row,result,result["reason"],done)
        self.single_row=result;self.log.put(dict(kind="single_frame",data=result))

    @property
    def priority_ids(self):
        return tuple(d for d,_ in self.gate.step.routes) if self.gate and not self.blocked and not self.closed else ()

    def task_region(self,region,image_shape):
        """Keep the ordinary tracker margin; include the entire A/B/C footprint."""
        if self.closed or self.blocked or self.gate is None:return region
        route=dict(self.gate.step.routes).get(region.region_id)
        if not route:return region
        polys=(self.geometry.binding.polygons_px if self.geometry else None)
        pts=np.vstack([polys[k] if polys else self.grid.polygon(k) for k in route])
        x,y,w,h=region.roi
        left,top=np.maximum(0,np.minimum([x,y],np.floor(pts.min(axis=0)).astype(int)))
        right,bottom=np.minimum(image_shape[1::-1],np.maximum([x+w,y+h],np.ceil(pts.max(axis=0)).astype(int)+1))
        roi=tuple(map(int,(left,top,right-left,bottom-top)))
        return region if roi==region.roi else replace(region,roi=roi)

    def check_field(self,observed):
        geo=self.geometry
        if geo is not None and hasattr(geo,"reference_corners") and (observed is None or
                max(math.dist(a,b) for a,b in zip(geo.reference_corners,observed.corners))>geo.max_drift):
            self.pause("mount_requires_recheck")

    def _events(self):
        if self.gate:
            for e in self.gate.events[self.event_idx:]:
                self.log.put(dict(kind="event",control_output=False,event=asdict(e)))
            self.event_idx=len(self.gate.events)

    def pause(self,reason):
        with self.lock:
            if self.blocked:return
            self.blocked=reason;self.reason=reason
            self._invalidate_single(reason)
            if self.gate and not self.gate.paused:
                self.gate.withdraw(reason,now_ns=max(self.gate.now,self.clock()),terminal=True);self._events()
            self.log.put(dict(kind="pause",reason=reason,now_ns=self.clock()))

    def tick(self):
        with self.lock:
            if self.closed or self.blocked:return
            now=self.clock()
            if self.log.error or now>=self.end:
                self.pause(self.log.error or "step_deadline");return
            if self.gate:
                self.gate.tick(now_ns=now)
                _,br,pending,_,_=self.receipts.snapshot()
                if pending or br!=self.baseline_breaks:
                    self.gate.withdraw("electrical_state_changed",now_ns=now)
                    self._invalidate_single("electrical_state_changed")
                if self.gate.paused or self.gate.reason in ("electrical_state_changed","evidence_expired"):
                    self.reason=self.gate.reason
                self._events()
            if self.single_row and now-self.single_row["receive_ns"]>ShadowBarrier.MAX_AGE_NS:
                self._invalidate_single("observation_expired")

    def start_watchdog(self):
        if self.watchdog is not None:return
        def watch():
            while not self.stop_clock.wait(.05):
                try:self.tick()
                except Exception as exc:self.pause("heartbeat_failed: "+str(exc));return
        self.watchdog=threading.Thread(target=watch,daemon=True);self.watchdog.start()

    def observe(self,view,states,field,roster,*,overload=False,follow_ns=None):
        with self.lock:
            if self.closed or self.blocked or not view:return
            p=view[0].packet; now=self.clock();ep,sdk=p.capture_key;ns=p.timing.receive_perf_counter_ns
            domain=(p.video_id,p.image_bgr.shape,p.timing.sensor_offset_x,p.timing.sensor_offset_y)
            segment=p.timing.recording_path
            if (field is not self.field or self.domain not in (None,domain) or any(r.packet is not p for r in view)):
                self.pause("source_domain_changed");return
            if ep!=self.epoch:
                if self.domain is None or segment==self.segment:
                    self.pause("capture_restart_requires_rebind");return
                # A recording transition can reset the SDK frame counter. Keep
                # the task deadline, never carry an identity or a streak across.
                if self.gate:
                    self.gate.withdraw("recording_epoch_changed",now_ns=now);self._events()
                self.log.put(dict(kind="epoch_rebind",old_epoch=self.epoch,epoch=ep,ns=ns))
                self.gate=None;self.event_idx=0;self.objects.clear();self.last_masks.clear();self.quarantine.clear();self.good_ns.clear()
                self.epoch=ep
                self._invalidate_single("recording_epoch_changed")
                if self.single:self.single=SingleStepSeries(self.context,"unbound",self.routes[0],ep,policy=self.policy)
                if self.geometry:self.geometry.epoch=ep
            self.domain=domain;self.segment=segment
            if now>=self.end or self.log.error:
                self.pause(self.log.error or "step_deadline");return
            if not ns or ns<self.start:return
            old=self.last_frame
            if (not 0<=now-ns<=250_000_000 or
                    old and ep==old[0] and (sdk<=old[1] or ns<=old[2])):
                self.reason="stale_or_duplicate_source"
                if self.gate:
                    self.gate.withdraw(self.reason,now_ns=now);self._events()
                self.log.put(dict(kind="rejected_frame",reason=self.reason,epoch=ep,sdk=sdk,receive_ns=ns,used_ns=now))
                if self.single:self._single_frame(p,None,Contact.UNCERTAIN,None,False,False,self.reason,now)
                self.rows=[];return
            rev,br,pending,volt,acks=self.receipts.snapshot()
            named={r.region_id:r for r in view}
            bodies={k:body for k,r in named.items() if states.get(k)=="following"
                    and (body:=component_pixels(r)) is not None}
            cells={k:self.grid.cell(named[k].components[0]["centroid_px"]) for k in bodies}
            if self.gate is None:
                self.reason="awaiting_source_baseline"
                if (0<=now-ns<=250_000_000 and not overload and not pending and len(roster)==self.count and
                    set(roster)==set(bodies) and len(set(cells.values()))==self.count and
                    all(a in cells.values() and b not in cells.values() and c not in cells.values() and
                        (volt.get(a),volt.get(b),volt.get(c))==(True,False,False) for a,b,c in self.routes)):
                    pairs=tuple((next(k for k in cells if cells[k]==r[0]),r) for r in self.routes)
                    if self.geometry:
                        for k,route in pairs:
                            px=self.geometry.measure(named[k],droplet=k,route=route,tracking_state="following")
                            if px is None or route[0] not in px.occupied or set(route[1:]) & px.possible_occupancy:
                                self.reason="registered_source_baseline_not_clear"
                                self.log.put(dict(kind="baseline_veto",id=k,epoch=ep,sdk=sdk,ns=ns))
                                if self.single:self._single_frame(p,None,Contact.UNCERTAIN,None,False,False,self.reason,now)
                                return
                    step=Step(self.context,ep,self.geometry.binding.manifest_sha256 if self.geometry else "unregistered",
                              self.rule,pairs,frozenset(set(roster)-{d for d,_ in pairs}))
                    self.gate=ShadowBarrier(step,start_ns=self.start,timeout_ns=self.end-self.start)
                    self.baseline_breaks=br;self.objects=dict(roster);self.last_masks=dict(bodies);self.anchors=dict(cells)
                    self.good_ns={k:ns for k in bodies}
                    self.bound_ns=ns
                    if self.single:self.single=SingleStepSeries(self.context,pairs[0][0],pairs[0][1],ep,policy=self.policy)
                    self.log.put(dict(kind="baseline",routes=pairs,anchors=cells,sdk=sdk,ns=ns))
            if self.gate and (br!=self.baseline_breaks or set(roster)!=set(self.objects)
                              or any(roster[k] is not t for k,t in self.objects.items())):
                self.pause("roster_or_receipt_discontinuity");return
            routes=dict(self.gate.step.routes) if self.gate else {}
            evidence=[];self.rows=[];lost=False;masks=[];sample=None;measured=None;measured_c=Contact.UNCERTAIN
            for k in sorted(set(roster)|set(self.objects)):
                route=routes.get(k,());body=bodies.get(k);r=named.get(k)
                trusted=bool(self.gate and body is not None and not overload)
                why=""
                if trusted:
                    collision=any(k!=j and overlaps(body,o) for j,o in bodies.items())
                    if (ns-self.good_ns[k]>ShadowBarrier.MAX_AGE_NS or collision or
                        not overlaps(self.last_masks[k],body) or competing_fragment(r,body,self.last_masks[k]) or
                        (route and cells[k] not in route) or (not route and cells[k]!=self.anchors[k])):
                        trusted=False;why="component_or_corridor_ambiguous";self.quarantine[k]=None
                    elif k in self.quarantine:
                        prev=self.quarantine[k]
                        if prev and prev[0]+1==sdk and 0<ns-prev[1]<=ShadowBarrier.MAX_GAP_NS and overlaps(prev[2],body):
                            self.quarantine.pop(k)
                        else:
                            trusted=False;why="identity_recheck"
                            self.quarantine[k]=(sdk,ns,body) if 0<=ns-self.good_ns[k]<=ShadowBarrier.MAX_AGE_NS else None
                    if trusted:self.last_masks[k]=body;self.good_ns[k]=ns
                elif self.gate:
                    self.quarantine[k]=None;why=states.get(k,"missing")
                if self.gate and not trusted:lost=True
                px=(self.geometry.measure(r,droplet=k,route=route,tracking_state="following")
                    if trusted and self.geometry else None)
                diagnostic=None
                if trusted and route and route in self.estimates:
                    diagnostic=self.estimates[route].measure(p.image_bgr,*body)
                if px and route and (not px.occupied or px.occupied.isdisjoint(route)
                                      or (not self.single and not px.occupied.issubset(route))):
                    trusted=False;lost=True;why="registered_occupancy_outside_route";self.quarantine[k]=None
                contact=classify(px,self.min_patch) if trusted and route else Contact.UNCERTAIN
                if self.single and trusted and route and px and hasattr(self.geometry,"transport"):
                    sample=self.geometry.transport.measure(body[1],body[0],*route[:2])
                    measured=px;measured_c=contact
                occ=px.occupied if px else frozenset()
                env=halo(px.possible_occupancy | set(route)) if px else frozenset()
                if self.gate:
                    evidence.append(Evidence(k,contact,occ,env,bool(trusted and px),self.gate.step,sdk,ns))
                self.rows.append(dict(id=k,route=route,identity=("following" if trusted else states.get(k,"missing")
                    if not self.gate else "untrusted"),task_bound=trusted,contact=contact.value,
                    identity_reason=why,estimated_b_outer_nominal_inner=diagnostic,roi=list(r.roi) if r else None,
                    component=r.components[0] if r and len(r.components)==1 else None,
                    occupied=sorted(occ) if px else None,possible_occupancy=sorted(px.possible_occupancy) if px else None,
                    resource_release_eligible=False,source_release=("occupied" if route and px and route[0] in px.possible_occupancy
                    else "clear_in_this_mask_only" if route and px and trusted else "unknown"),
                    pixels=([px.on_b,px.c_outer,px.c_nominal,px.c_inner,px.c_front_patch] if px else None)))
                if r is not None and r.mask is not None:
                    row=self.rows[-1]
                    row["mask"]=f"masks/{ep}_{sdk}_{len(self.rows)}.png"
                    masks.append((row,r.mask))
            done=self.clock();self.frames+=1;self.last_age=(done-ns)/1e6;self.last_ns=ns
            applied=False
            if self.gate:
                applied=all(a in acks and self.bound_ns<acks[a][1]<ns and
                        (volt.get(a),volt.get(b),volt.get(c))==(False,True,False) for a,b,c in self.routes)
                self.gate.observe(Frame(self.gate.step,sdk,ns,tuple(evidence),frozenset(),
                    not pending and rev==self.receipts.snapshot()[0],bool(applied and self.geometry and not lost and
                    (not self.single or measured and measured.possible_occupancy.issubset(self.routes[0])))),
                    now_ns=done)
                self._events();self.reason=self.gate.reason
                if lost:self.reason="identity_uncertain_group_hold"
                elif not self.geometry:self.reason="registration_missing"
                elif self.min_patch is None:self.reason="collecting_e1_no_validated_rule"
            if self.single:
                idle=not pending and rev==self.receipts.snapshot()[0]
                self._single_frame(p,sample,measured_c,measured,bool(applied and idle),bool(
                    applied and idle and not lost and self.gate and not self.gate.paused and measured
                    and measured.occupied and measured.possible_occupancy.issubset(self.routes[0])),
                    self.reason if sample is None else "",self.clock())
            for row in self.rows:
                row["frames"]=self.gate.streak.get(row["id"],(0,))[0] if self.gate else 0
                if row["task_bound"] and 0<=self.last_age<=250:
                    k=row["id"];self.valid_counts[k]=self.valid_counts.get(k,0)+1
            self.last_frame=(ep,sdk,ns)
            saved=[row.copy() for row in self.rows]
            artifacts={r["mask"]:mask for r,mask in masks}
            self.log.put(dict(kind="observation",capture_epoch=ep,sdk=sdk,receive_ns=ns,used_ns=done,
                    barrier_end_ns=self.clock(),
                    follow_ns=follow_ns,group_received_ns=now,age_ms=self.last_age,recording=p.timing.recording_path,
                    step=self.context,rows=saved,reason=self.reason,receipt_sequences=acks,pending_request=pending,
                    observed_electrode_state=volt,
                    ready=bool(self.gate and self.gate.ready),control_output=False),
                    [(r,artifacts[r["mask"]]) for r in saved if "mask" in r])

    def close(self):
        with self.lock:
            if self.closed:return
            self.stop_clock.set();self.pause("session_ended");self.closed=True
        if self.watchdog:self.watchdog.join()
        self.log.close()
