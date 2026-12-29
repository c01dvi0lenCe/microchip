"""Release one applied layout phase at a time, on current camera evidence."""
import time

from .zju_global import THROATS


def phase_permission(plan, k, states, present, pools, uncertain, sample_ns):
    from dmf.vision.live_array_sites import AGE_NS
    from dmf.vision.phase_body_contact import destinations
    tasks = destinations(plan.routes, k)
    expected = {b for b, _, _ in tasks.values()}
    supply_start = k==0 and k+1<plan.length and any(start==1 for _,start,_,_ in plan.pulls.values())
    if (not tasks and not supply_start) or len(expected) != len(tasks):
        return None, '本拍目标缺失或重合'
    earliest = sample_ns
    supported = set(expected)
    missing = []
    for name, (b, c, _) in tasks.items():
        if b > 400:
            pull = plan.pulls.get(name)
            if not (pull and pull[1] <= k < pull[2] and THROATS[pull[0]] == b
                    and b in plan.run_outlets and pull[0] in pools):
                missing.append(b)
            continue  # A filled source authorizes a feed operation, not a detached drop.
        row = states.get(name, {})
        bootstrap = k == 0
        ok = row.get('arrived') if bootstrap else row.get('step_ready')
        stamp = row.get('body_ns' if bootstrap else 'evidence_ns')
        if (row.get('b'), row.get('c')) != (b,c) or not ok or stamp is None:
            missing.append(b)
            continue
        earliest = min(earliest, stamp)
        if c and not bootstrap and row.get('exclusive_front'):
            supported.add(c)
    if missing:
        return None, '待确认电极：' + '、'.join(map(str, sorted(missing)))
    if k + 1 < plan.length:
        extra = (present - expected) | (uncertain - supported)
        if extra:
            return None, '另有占据或未辨清：' + '、'.join(map(str, sorted(extra)))
        for name, (pool, throat_phase, _, _) in plan.pulls.items():
            if throat_phase == k+1 and pool not in pools:
                return None, f'下一拍供液池 {pool} 未确认'
    return earliest + AGE_NS, ''


def protective_hold(app, seq, reason):
    k = max(0,seq.index-1)
    base=seq.plan.active_at(k)
    if (seq.index and seq.pending is None and seq.transfer_ack_at is None and
            app.is_connected and not app.hardware_state_uncertain and
            app._active_electrode_ids()==base and not app._open_loop_state_rejection(base)):
        app._zju_enter_refill('vision_hold_for_review')
    else:seq.suspended=True
    app._timed_mix_step_requested = False
    app.open_loop_pause_btn.config(text='恢复')
    app.open_loop_status_var.set(f'视觉保护暂停：{reason}；保持第 {k} 拍')
    app.log(app.open_loop_status_var.get())
    app._open_loop_journal.step('vision_protective_hold',k,seq.active_id or (),seq.plan.positions_at(k))
    app._open_loop_journal.visual_decision('hold',k,app._zju_applied_ns,seq.visual_domain,{},reason=reason)


def next_visual_request(app, seq, now):
    """Called directly by the single hardware pump. No readiness bit is queued."""
    seq.visual_send_until = None
    if (seq.suspended or not seq.running or seq.pending is not None or
            app._timed_mix_release_requested or app._timed_mix_disconnect_requested):
        return None
    if not seq.index and seq.transfer_ack_at is None:
        # Explicitly armed by the operator; only establish the initial electrode frame.
        try:
            _,source=app.layout_desk.checked()
            if (not app.layout_desk.detecting or source['domain']!=seq.visual_domain or
                    source['reference_generation']!=seq.visual_generation or
                    app._letter_observer.copper.revision!=seq.visual_revision):
                raise ValueError('起点或装夹参考已变，请重新规划')
            from dmf.vision.live_array_sites import AGE_NS
            seq.visual_send_until=app.layout_desk.window.rows[-1][3]+AGE_NS
        except ValueError as exc:
            seq.stop();app.log(f'视觉启动取消：{exc}');return None
        return seq.next_request(now)
    if seq.transfer_ack_at is not None:
        return seq.next_request(now)  # ACK-timed trim of this SAME dispense phase.
    if getattr(seq,'pause_after_phase',False) or seq.deadline is None:
        return None
    k = seq.index-1
    desk = app.layout_desk
    anchor = app._zju_applied_ns
    ns = time.perf_counter_ns()
    if (not desk.detecting or not app.camera_running or seq.visual_generation != desk.generation
            or app._letter_observer.copper.revision!=seq.visual_revision
            or not app.is_connected or app.hardware_state_uncertain):
        protective_hold(app,seq,'相机、参考或设备状态已改变');return None
    if ns-anchor >= 20_000_000_000:
        protective_hold(app,seq,'20 秒未取得整拍有效证据');return None
    if now < seq.deadline:
        return None
    expected = seq.plan.active_at(k)
    reason = app._open_loop_state_rejection(expected)
    if app._active_electrode_ids()!=expected or reason:
        protective_hold(app,seq,reason or '画布和电极回执不符');return None
    if seq.index < seq.plan.length and (reason:=seq.plan.limit_reason(seq.index, app._zju_limits)):
        protective_hold(app,seq,reason);return None
    try:
        domain,present,pools,uncertain,generation = desk.snapshot()
        if domain != seq.visual_domain or generation != seq.visual_generation:
            protective_hold(app,seq,'本次相机或参考已变，须重新规划');return None
        rows = desk.window.rows
        if rows[0][3] <= anchor:
            raise ValueError('等待本拍回执之后的新帧')
        observer = app._letter_observer
        ctx = (seq,k,anchor,'实物')
        if observer.hardware_step() != (seq,k,anchor):
            raise ValueError('等待匹配当前拍的电极回执')
        if (not observer.body_review.key or observer.body_review.key[:2]!=(ctx,domain)
                or observer.body_review.last != (rows[-1][2],rows[-1][3])):
            raise ValueError('等待同一相机帧的位置和轮廓')
        states = observer.body_review.states(ctx,domain,time.perf_counter_ns())
        until,reason = phase_permission(seq.plan,k,states,present,pools,uncertain,rows[-1][3])
        if until is None or time.perf_counter_ns()>until:
            raise ValueError(reason or '有效证据已过期')
    except ValueError as exc:
        text=f'第 {k} 拍保持：{exc}'
        if app.open_loop_status_var.get()!=text:app.open_loop_status_var.set(text)
        return None
    terminal = seq.index == seq.plan.length
    app._open_loop_journal.visual_decision('terminal' if terminal else 'advance',k,anchor,domain,
        {n:{'target':r['b'],'next':r['c'],'sdk':r['body_frame'] if k==0 else r['evidence_frame'],
            'observed_ns':r['body_ns'] if k==0 else r['evidence_ns']} for n,r in states.items()},
        frame=rows[-1][2],expires=until)
    app._open_loop_journal.step('vision_terminal_confirmed' if terminal else 'vision_group_confirmed',
                                k,expected,seq.plan.positions_at(k))
    if app._open_loop_journal.error:
        seq.stop();return None
    if time.perf_counter_ns()>until:
        return None
    if not terminal:seq.visual_send_until = until
    return seq.next_request(now,manual_step=True)
