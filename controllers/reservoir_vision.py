"""Read-only operator setup for local outlet observations."""
from dataclasses import asdict
import json
import math
import tkinter as tk
from tkinter import ttk

from dmf.layout import SIDE_RESERVOIR_LARGE, electrode_id
from dmf.vision.reservoir_watch import MixWindow, OutletSeed, OutletWatch, PickedSeed, mix_region_id, outlet_cells, overlap
from dmf.vision.task_regions import contains_roi


def observation_key(r):
    return (r.packet.video_id,r.packet.capture_key,r.packet.timestamp_s,r.region_id,r.epoch,r.roi)


class ReservoirVisionMixin:
    def _choose_reservoir(self):
        if self.camera_recording or self._recording_vision or self._vision_detector:
            self.vision_status_var.set('重新定位前请先结束本段录像并停止检测');return
        if self._latest_camera_packet is None:
            self.vision_status_var.set('请先开启相机预览并等待画面');return
        win=tk.Toplevel(self.root);win.transient(self.root);win.title('定位液滴');win.grab_set()
        ids=sorted(electrode_id(*c) for c in SIDE_RESERVOIR_LARGE)
        field=ttk.Combobox(win,state='readonly',values=ids,width=8)
        field.set(414);field.pack(padx=16,pady=8)
        def select():
            reservoir=int(field.get());win.destroy();self._start_outlet_selection(reservoir)
        ttk.Button(win,text='定位出口',command=select).pack(pady=(0,10))
        from .move_discovery import find_once
        ttk.Button(win,text='从芯片快照找移动液滴',command=lambda:(win.destroy(),find_once(self))).pack(pady=(0,8))
        ttk.Button(win,text='点选阵列中的两滴（移动）',command=lambda:(win.destroy(),self._start_pair_pick(move_only=True))).pack(pady=(0,8))
        ttk.Button(win,text='点选计划汇合的两滴',command=lambda:(win.destroy(),self._start_pair_pick())).pack(pady=(0,8))
        if self.vision_mode_var.get()=='储液池跟随':
            if len(self._outlet_seeds)==2 and all(isinstance(s,OutletSeed) for s in self._outlet_seeds.values()):
                pair=tuple(sorted(self._outlet_seeds))
                def mix():
                    win.destroy();self._toggle_outlet_mix()
                ids='、'.join(str(s.reservoir) for s in self._outlet_seeds.values())
                ttk.Button(win,text=('取消计划混合' if self._mix_pair==pair else f'观察这两路混合（{ids}）'),
                           command=mix).pack(pady=(0,8))
            def clear():
                win.destroy();self._cancel_vision_selection()
                self._outlet_seeds={};self._outlet_tracks={};self._vision_pixel_regions=[]
                self._mix_pair=();self._mix_window=None;self._mix_target=None
                self._watch_domain=None;self._vision_last_regions=None;self.vision_mode_var.set('单任务')
                self.vision_status_var.set('已清空加样口，可重新选择储液池或检测区域')
            ttk.Button(win,text='清空已选出口',command=clear).pack(pady=(0,8))

    def _start_pair_pick(self,*,move_only=False):
        p=self._latest_camera_packet
        if p is None or self.camera_recording or self._recording_vision or self._vision_detector:return
        self._cancel_vision_selection();self._vision_selecting=True;self._vision_selection_role='picked_pair'
        self._pair_clicks=[];self._pick_domain=self._packet_domain(p);self._pick_move_only=move_only
        self.vision_view_var.set('原图');self.vision_status_var.set('点第一滴内部（选择时请保持液滴不动）')

    def _picked_pair_click(self,event):
        p=self._latest_camera_packet
        if p is None or self._packet_domain(p)!=self._pick_domain:
            self._cancel_vision_selection();self.vision_status_var.set('画面变化，请重新点选两滴');return
        xy=self._camera_native_point(event)
        if xy is None:return
        self._pair_clicks.append(xy)
        move=getattr(self,'_pick_move_only',False)
        prompts=('点第二滴内部，不要点旁观液滴','点一个清楚的核心电极中心' if move else '点计划汇合的电极中心',
                 '点上一个电极的上下或左右相邻电极中心，用于估计格距')
        if len(self._pair_clicks)<=3:
            self.vision_status_var.set(prompts[len(self._pair_clicks)-1]);return
        a,b,target,neighbor=self._pair_clicks
        h,w=p.image_bgr.shape[:2];bounds=self._vision_roi or (0,0,w,h)
        pitch=math.dist(target,neighbor)
        seeds=[PickedSeed(k,xy,pitch,bounds) for k,xy in zip(('dropA','dropB'),(a,b))]
        try:
            regs=[s.initial() for s in seeds]
            if not all(contains_roi(bounds,(*pt,1,1)) for pt in (target,neighbor)):
                raise ValueError('电极不在观察范围')
            if overlap(regs[0].roi,regs[1].roi):raise ValueError('两滴已过近，请在它们分开时点选')
        except ValueError as exc:
            self._pair_clicks=[];self.vision_status_var.set(f'{exc}；请重新点第一滴');return
        self._outlet_seeds=dict(zip((r.region_id for r in regs),seeds));self._outlet_tracks={}
        self._mix_pair=() if move else tuple(sorted(self._outlet_seeds))
        self._mix_target=None if move else target;self._mix_window=None
        self._vision_pixel_regions=regs;self._watch_domain=self._pick_domain
        self._vision_last_regions=None;self._vision_follow_open_loop=False
        self.vision_mode_var.set('储液池跟随');self._cancel_vision_selection();self._show_camera_bgr(p.image_bgr)
        self.vision_status_var.set('已选移动液滴 A、B，点击“开始检测”；不必录像' if move else
                                   '已选两滴与汇合点。点击“开始检测”；只观察，不判混匀')

    def _toggle_outlet_mix(self):
        if (self.camera_recording or self._recording_vision or self._vision_detector or
                self.vision_mode_var.get()!='储液池跟随' or len(self._outlet_seeds)!=2):return
        pair=tuple(sorted(self._outlet_seeds))
        self._mix_window=None;self._outlet_tracks={}
        self._vision_pixel_regions=[s.initial() for s in self._outlet_seeds.values()]
        if self._mix_pair==pair:
            self._mix_pair=();self._mix_target=None;self._cancel_vision_selection()
            self.vision_status_var.set('已取消计划混合，分别观察');return
        packet=self._latest_camera_packet
        if packet is None or self._watch_domain!=self._packet_domain(packet):
            self.vision_status_var.set('采集域已变化，请重新选择出口');return
        self._cancel_vision_selection();self._vision_selecting=True;self._vision_selection_role='mix_target'
        self.vision_view_var.set('原图')
        self.vision_status_var.set('请在相机预览上点一下预定汇合电极的中心，不用拖框')

    def _mix_target_click(self,event):
        packet=self._latest_camera_packet
        if packet is None or len(self._outlet_seeds)!=2 or self._watch_domain!=self._packet_domain(packet):
            self._cancel_vision_selection();self.vision_status_var.set('画面已变化，请重新定位出口');return
        point=self._camera_native_point(event)
        if point is None or not all(contains_roi(s.bounds,(*point,1,1)) for s in self._outlet_seeds.values()):
            self.vision_status_var.set('请点图像内的预定汇合电极');return
        self._mix_target=point;self._mix_pair=tuple(sorted(self._outlet_seeds));self._cancel_vision_selection()
        self._show_camera_bgr(packet.image_bgr)
        self.vision_status_var.set('两路和汇合点已指定，靠近汇合点时共用局部框；仅记录')

    def _start_outlet_selection(self,reservoir):
        packet=self._latest_camera_packet
        if self.camera_recording or self._recording_vision or self._vision_detector or packet is None:return
        _,first,second=outlet_cells(reservoir)
        self._outlet_pick=(reservoir,self._packet_domain(packet),None)
        self._vision_selection_role='outlet';self._vision_selecting=True;self._vision_select_start=None
        self.vision_view_var.set('原图')
        binding=self._vision_binding
        if (binding and self._watch_domain==self._packet_domain(packet) and binding.acquisition_id==packet.video_id
                and binding.image_size==packet.image_bgr.shape[1::-1] and first in binding.polygons_px and second in binding.polygons_px):
            def center(i):
                pts=binding.polygons_px[i]
                return tuple((min(q)+max(q))/2 for q in zip(*pts))
            self._install_outlet(reservoir,center(first),center(second));return
        self.vision_status_var.set(f'储液池 {reservoir}：点出口旁第一个核心电极 {first} 的中心，再点向内相邻的 {second}；不用拖框')

    def _outlet_click(self,event):
        point=self._camera_native_point(event);packet=self._latest_camera_packet
        if not self._outlet_pick or packet is None:return
        reservoir,domain,first=self._outlet_pick
        if domain!=self._packet_domain(packet):
            self._cancel_vision_selection();self.vision_status_var.set('相机画面已变化，请重新选择储液池');return
        if point is None:
            self.vision_status_var.set('请点相机图像内部，不要点预览留白');return
        if first is None:
            self._outlet_pick=(reservoir,domain,point)
            self.vision_status_var.set(f'再点向阵列内部相邻的 {outlet_cells(reservoir)[2]} 号电极中心')
            self._show_camera_bgr(packet.image_bgr);return
        self._install_outlet(reservoir,first,point)

    def _install_outlet(self,reservoir,first,second):
        packet=self._latest_camera_packet;h,w=packet.image_bgr.shape[:2]
        try:
            seed=OutletSeed(reservoir,first,second,self._vision_roi or (0,0,w,h))
            region=seed.initial()
            seeds={k:s for k,s in self._outlet_seeds.items() if isinstance(s,OutletSeed)} if self.vision_mode_var.get()=='储液池跟随' else {}
            seeds[region.region_id]=seed
            if any(overlap(region.roi,s.initial().roi) for k,s in seeds.items() if k!=region.region_id):
                raise ValueError('该出口与其他已选出口范围重叠')
        except ValueError as exc:
            self._outlet_pick=(reservoir,self._packet_domain(packet),None)
            self.vision_status_var.set(f'{exc}；重新点 {outlet_cells(reservoir)[1]}、{outlet_cells(reservoir)[2]}');return
        self._outlet_seeds=seeds;self._outlet_tracks={}
        self._mix_pair=();self._mix_window=None;self._mix_target=None
        self._vision_pixel_regions=[s.initial() for s in seeds.values()]
        self._vision_last_regions=None;self._vision_follow_open_loop=False
        self.vision_mode_var.set('储液池跟随');self._watch_domain=self._packet_domain(packet)
        self._cancel_vision_selection()
        self.vision_status_var.set(f'储液池 {reservoir} 出口已定位，共 {len(seeds)} 个。点击“开始检测”。'+
            ('若计划混合，再点“按储液池”指定这两路' if len(seeds)==2 else '仍可添加其他加样口'))
        self._show_camera_bgr(packet.image_bgr)

    def _cancel_vision_selection(self,event=None):
        self._outlet_pick=None;self._vision_select_start=None;self._vision_drag_end=None;self._vision_selecting=False
        if event is not None:self.vision_status_var.set('已取消本次定位')

    def _arm_outlet_tracks(self):
        self._mix_window=None
        self._outlet_tracks={k:OutletWatch(s,continuous_move=not self._mix_pair) for k,s in self._outlet_seeds.items()}
        self._vision_pixel_regions=[t.region for t in self._outlet_tracks.values()]
        if self._recording_vision:
            picked=all(isinstance(s,PickedSeed) for s in self._outlet_seeds.values())
            self._recording_vision['data']['seed_kind']='in_place_clicks' if picked else 'reservoir_outlets'
            self._recording_vision['data']['picked_pixel_seeds' if picked else 'outlet_pixel_seeds']=[
                asdict(seed) for seed in self._outlet_seeds.values()]
            if self._mix_pair:
                self._recording_vision['data']['planned_mix_regions']={
                    'separate':list(self._mix_pair),'joint':mix_region_id(self._outlet_seeds.values()),'target_px':self._mix_target}

    def _follow_outlets(self,group,fresh,detector):
        tracks=self._outlet_tracks
        packet=group[0].packet
        self._task_display_parts={}
        source=(packet.video_id,packet.capture_key[0],packet.timestamp_clock_domain)
        joint=getattr(self,'_mix_window',None)
        if joint is not None:
            if len(group)!=1 or (group[0].region_id,group[0].roi,group[0].epoch)!=(
                    joint.region.region_id,joint.region.roi,joint.region.epoch):return
            joint.observe(group[0].components,source,fresh)
            self._task_display_parts[joint.region.region_id]=(observation_key(group[0]),joint.accepted)
            self._vision_pixel_regions=[joint.region]
            detector._event('mix_observation',joint.region.region_id,packet.capture_identity,json.dumps(dict(
                state=joint.state,capture_epoch=packet.capture_key[0],fresh=fresh,verified_mixing=False,
                candidates=[p['centroid_px'] for p in joint.accepted],ignored_slivers=joint.ignored_slivers,
                next_roi=joint.region.roi,epoch=joint.region.epoch)),packet=packet)
            return
        if set(tracks)!={r.region_id for r in group}:return
        ns=getattr(getattr(packet,'timing',None),'receive_perf_counter_ns',None)
        seconds=packet.timestamp_s if ns is None else ns/1e9
        previous={k:(t.state,t.region) for k,t in tracks.items()}
        for r in group:
            t=tracks[r.region_id];p=r.packet
            t.observe(type(t.region)(r.region_id,r.roi,r.epoch),r.components,source=(p.video_id,p.capture_key[0],p.timestamp_clock_domain),
                      frame_id=p.capture_identity,seconds=seconds,fresh=fresh)
            self._task_display_parts[r.region_id]=(observation_key(r),t.accepted)
        if fresh and getattr(self,'_mix_pair',())==tuple(sorted(tracks)):
            joint=MixWindow.near_pair(tuple(tracks.values()),source,packet.capture_identity,seconds,self._mix_target)
            if joint is not None:
                self._mix_window=joint;self._vision_pixel_regions=[joint.region]
                detector._event('mix_window_open',joint.region.region_id,packet.capture_identity,json.dumps(dict(
                    pair=self._mix_pair,roi=joint.region.roi,capture_epoch=packet.capture_key[0],
                    centers=[t.center for t in tracks.values()])),packet=packet)
                return
        blocked=set()
        for k,t in tracks.items():
            for j,o in tracks.items():
                if k!=j and (overlap(t.region.roi,o.region.roi) or overlap(t.region.roi,previous[j][1].roi)):
                    blocked.update((k,j))
        for k in blocked:
            tracks[k].block('conflict');tracks[k].region=previous[k][1]
            self._task_display_parts.pop(k,None)
        for k,t in tracks.items():
            detector._event('outlet_observation',k,packet.capture_identity,json.dumps(dict(
                state=t.state,fresh=fresh,capture_epoch=packet.capture_key[0],
                observed_center=t.center if fresh and t.accepted and t.state=='following' and t.last[1:]==(
                    packet.capture_identity,seconds) else None,
                next_roi=t.region.roi,epoch=t.region.epoch)),packet=packet)
        self._vision_pixel_regions=[t.region for t in tracks.values()]

    def _outlet_status(self):
        joint=self._mix_window
        if joint is not None:
            states={'awaiting':'等待同框结果','one_contour':'一个连通轮廓','two_contours':'两个独立轮廓',
                    'clipped':'轮廓触边','empty':'未见候选','ambiguous':'多于两个候选','unavailable':'证据不足',
                    'unmatched':'面积或位置不符'}
            return '混合区：'+states[joint.state]
        labels={'waiting':'等待出滴','candidate':'候选待复核','multiple':'候选不唯一','following':'局部跟随',
                'ambiguous':'身份不明','lost':'需重新定位','conflict':'邻域重叠','reconfirm':'原位待复核'}
        return '；'.join(f'{k} {labels[t.state]}' for k,t in self._outlet_tracks.items())
