"""Single-reader transport used only by the real operator window.

P1M1 keeps its original locked link. P2H1 uses checked readback as the lease
and a dedicated, single-use path for explicit operator requests.
"""
from __future__ import annotations

from dataclasses import asdict
import time

from .dual_power import PROFILE, PowerProbe, PowerStatus, encode
from .p1_link import P1Error, P1Link


class OperatorLink(P1Link):
    UI_MAX_AGE = 1.2

    def __init__(self, port, *, notify=None, handshake_timeout=1.2,
                 heartbeat_interval=.16, heartbeat_timeout=.45):
        super().__init__(port, notify=notify, handshake_timeout=handshake_timeout,
                         heartbeat_interval=heartbeat_interval, heartbeat_timeout=heartbeat_timeout)
        self._seq = 0
        self._pending = self._action = self._intent = None
        self._due = self._sampled = 0.
        self._ui_tick = time.monotonic()
        self.power = None

    def _observe_status(self, line):
        # The first, tagged and read-only probe fixes the profile for this port.
        if self.status is None and line.startswith("BP:P2H1:"):
            self.status = PowerProbe.parse(line, self._tag)
            self.profile = PROFILE
            self._emit("backplane_status", **asdict(self.status), scan_ok=self.status.scan_ok, line=line)
            return
        super()._observe_status(line)

    def operator_tick(self):
        """Called by Tk, never the RX worker. A suspended GUI cannot hold HV."""
        self._ui_tick = time.monotonic()

    @property
    def power_busy(self):
        return bool(self._action or self._off_pending or
                    (self._pending and self._pending[1] != "POLL"))

    @property
    def matrix_blocked(self):
        with self._lock:
            return self.profile == PROFILE and (
                not self.ready or self.power_busy or self.power is None or not self.power.digital.scan_ok
                or time.monotonic() - self._sampled >= self._ttl)

    def request_power(self, op, revision, target=None):
        """Queue once and return immediately. RX checks again before writing."""
        with self._lock:
            if self.profile != PROFILE or not self.ready or not self.power:
                raise P1Error("需要连接 P2H1 双路控制背板并取得实时回读")
            if self.power_busy or time.monotonic() - self._sampled >= self._ttl:
                raise P1Error("前次操作待确认或采样已过期")
            self.power.can_request(op, revision, target)
            self._action = (op, revision, target, time.monotonic() + self._ttl)

    def _forget_power(self):
        self.power = self._action = self._pending = self._intent = None
        self._due = 0.

    def emergency(self, reason):
        """Bypass a worker holding the matrix transaction lock. Require reconnect."""
        if self.profile == PROFILE:
            self._fail(reason)

    def send(self, line, *, deadline=None):
        # As with P1, no raw caller may send HV or handshake commands.
        if self.profile != PROFILE:
            return super().send(line, deadline=deadline)
        with self._lock:
            if line == "ALL_OFF":
                self._forget_power()
            elif self.matrix_blocked:
                return False
            return super().send(line, deadline=deadline)

    def _fail(self, reason):
        with self._lock:
            if self.profile == PROFILE:
                self._forget_power()
                if not self.error and self._paired and not self._closing and not self._off_pending:
                    try:
                        self._off_pending = True
                        self._write("ALL_OFF", time.monotonic() + .1)
                    except Exception:
                        pass  # no inference of release; the independent MCU lease expires
            super()._fail(reason)

    def _next_request(self):
        with self._lock:
            if not self.ready or self._off_pending:
                return
            now = time.monotonic()
            if (self._intent or self._action) and now - self._ui_tick >= self.UI_MAX_AGE:
                raise P1Error("操作窗口无响应，已停止续期")
            if self._pending:
                if now >= self._pending[-1]:
                    raise P1Error("双路高压回执超时，状态未知")
                return
            if not self._action and now < self._due:
                return
            if self._action:
                op, revision, target, expires = self._action
                self._action = None
                if now >= expires or now - self._sampled >= self._ttl:
                    raise P1Error("操作确认过期")
                self.power.can_request(op, revision, target)
            else:
                op, revision, target = "POLL", 0, None
            self._seq += 1
            cmd = encode(self._tag, self._seq, op, revision, target)
            self._pending = (self._seq, op, target, revision, now + self._ttl)
            self._write(cmd, now + self._ttl)
            if op != "POLL":
                self._emit("power_request", operation=op, line=cmd,
                           requested_bus_v=target.bus if target else "",
                           requested_hz=target.hz if target else "")

    def _process_power(self, line):
        with self._lock:
            if self._off_pending or self._closing or self.error:
                return  # ACK:ALL_OFF fences replies already in flight
            if not self._pending or time.monotonic() >= self._pending[-1]:
                raise P1Error("非预期或过期的高压回执")
            seq, op, target, revision, _ = self._pending
            s = PowerStatus.parse(line, self._tag, seq)
            s.verify_request(op, target, revision)
            if (op == "POLL" and s.energized and self.power and
                    (s.revision != self.power.revision or
                     s.state not in (self.power.state, "RUN"))):
                raise P1Error("未经确认的调压或状态变化")
            if op != "POLL" and s.result == "OK":
                self._intent = target
            if s.energized:
                if not self._intent or (s.bus, s.hz) != (self._intent.bus, self._intent.hz):
                    raise P1Error("收到未经本次会话确认的高压输出状态")
            else:
                self._intent = None
            self.power = s
            self.status = s.digital
            self._pending = None
            self._sampled = time.monotonic()
            self._due = self._sampled + self._interval
        self._emit("power_status", operation=op, line=line, **s.fields())

    def _read(self):
        if self.profile != PROFILE:
            super()._read()
            return
        try:
            while not self._stop.is_set():
                self._next_request()
                line = self._readline()
                if not line or self._stop.is_set():
                    continue
                if line.startswith("HV:"):
                    self._process_power(line)
                elif line.startswith(("ACK:", "ERR:")):
                    self._dispatch_common(line)
                elif line == "OK: MODE FIXED_20X21" or (
                        line.startswith("OK: FREQ ") and line[9:].isdigit()):
                    self._emit("serial_message", line=line)
                else:
                    raise P1Error("双路运行时串口收到无法识别的回执")
        except Exception as exc:
            if not self._stop.is_set():
                self._fail(exc)

    def close(self, *, released=False):
        if self.profile != PROFILE:
            return super().close(released=released)
        with self._lock:
            self._closing = True
            self._forget_power()
        # Always require a new stop; an earlier matrix release predates any
        # possible power request and cannot establish the current state.
        return super().close(released=False)
