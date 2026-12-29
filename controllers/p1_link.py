"""Paired P1 matrix monitor serial transport. No ADC, DAC, bridge or HV commands."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re
import secrets
import threading
import time

from dmf.recording import clock_stamp

PROFILE = "P1M1"
BAUD = 115200
_STATUS = re.compile(
    r"BP:P1M1:([0-9A-F]{8}):PG5=([01]):PG12=([01]):OVP=([01]):"
    r"F=([0-9A-F]{2}):SCAN_OK=([01]):HV=LOCK"
)
_COMMAND = re.compile(
    r"ALL_OFF|(?:BEGIN|COMMIT|ABORT):[0-9]{1,10}|SET:[0-9]{1,3}:[01]|"
    r"BLOCK:[0-9]{1,2}:[0-9A-F]{5}:[0-9A-F]{5}|MODE\?|FREQ\?"
)


class P1Error(RuntimeError):
    pass


@dataclass(frozen=True)
class P1Status:
    pg5: bool
    pg12: bool
    ovp_ok: bool
    faults: int
    permission: bool

    @property
    def scan_ok(self):
        return self.pg5 and self.pg12 and self.ovp_ok and not self.faults and self.permission

    @classmethod
    def parse(cls, line, expected_tag):
        match = _STATUS.fullmatch(line)
        if not match or match[1] != expected_tag:
            raise P1Error("未匹配 P1M1 背板监测固件或本次查询标记")
        return cls(match[2] == '1', match[3] == '1', match[4] == '1',
                   int(match[5], 16), match[6] == '1')

    def display(self):
        return (f"PG5={int(self.pg5)}  PG12={int(self.pg12)}  OVP_OK={int(self.ovp_ok)}  "
                f"故障码 {self.faults:02X}  高压请求锁定")


class P1Link:
    """One port, one reader and one transaction client per physical connection.

    A tagged, read-only probe is the only command sent to unidentified firmware.
    The initial handshake reads synchronously. Only then does the reader start.
    It never calls Tk. The serial port must have bounded read and write timeouts.
    """

    profile = PROFILE

    def __init__(self, port, *, notify=None, handshake_timeout=1.2,
                 heartbeat_interval=.5, heartbeat_timeout=1.5):
        self.port = port
        self.notify = notify
        self.status = None
        self.client = None
        self.reader = None
        self.error = ""
        self.notice_error = ""
        self._tag = secrets.token_hex(4).upper()
        self._handshake_timeout = handshake_timeout
        self._interval = heartbeat_interval
        self._ttl = heartbeat_timeout
        self._lock = threading.RLock()
        self._close_lock = threading.Lock()
        self._stop = threading.Event()
        self._closing = False
        self._ready = False
        self._paired = False
        self._off_pending = False
        self._closed = False
        self._released = False
        self._partial = bytearray()
        self._partial_since = 0.
        self._write_timeout = port.write_timeout

    @property
    def is_open(self):
        return not self._closed and self.port.is_open

    @property
    def ready(self):
        return self._ready and not self._closing and not self.error and self.is_open

    def _emit(self, kind, **values):
        if self.notify:
            try:
                self.notify(dict(event=kind, **clock_stamp(), profile=self.profile, session=self._tag, **values))
            except Exception as exc:
                self.notice_error = str(exc)

    def _fail(self, reason):
        with self._lock:
            if self.error:
                return
            self.error = str(reason) or "serial link lost"
            self._ready = False
            if self.client:
                self.client.inhibit(self.error)
        self._emit('state_unknown', error=self.error)

    def _write(self, line, deadline=None):
        payload = (line + "\r\n").encode("ascii")
        with self._lock:
            if not self.is_open:
                raise P1Error("串口已关闭")
            timeout = self._write_timeout
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise P1Error("串口写入超时")
            if self.port.write_timeout != timeout:
                self.port.write_timeout = timeout
            if self.port.write(payload) != len(payload):
                raise P1Error("串口未写入完整指令")

    def _readline(self):
        chunk = self.port.readline(129 - len(self._partial))
        now = time.monotonic()
        if self._partial and now - self._partial_since > .2:
            raise P1Error("串口回执不完整")
        if not chunk:
            if not self.port.is_open:
                raise P1Error("串口已断开")
            return None
        if not self._partial:
            self._partial_since = now
        self._partial.extend(chunk)
        if len(self._partial) > 128:
            raise P1Error("串口回执过长")
        if not self._partial.endswith(b"\n"):
            return None
        data = bytes(self._partial)
        self._partial.clear()
        if not data.endswith(b"\r\n") or any(ch < 32 or ch > 126 for ch in data[:-2]):
            raise P1Error("串口回执格式异常")
        return data[:-2].decode("ascii")

    def _exchange(self, line):
        end = time.monotonic() + self._handshake_timeout
        self._write(line, end)
        while time.monotonic() < end:
            reply = self._readline()
            if time.monotonic() >= end:
                break
            if reply:
                return reply
        raise P1Error("未收到背板固件的有效应答")

    def _observe_status(self, line):
        self.status = P1Status.parse(line, self._tag)
        self._emit('backplane_status', **asdict(self.status), scan_ok=self.status.scan_ok, line=line)
        if not self.status.scan_ok:
            raise P1Error("背板不允许扫描，" + self.status.display())

    def connect(self, client):
        if self.client is not None or self._closed:
            raise P1Error("连接实例不得复用")
        self.client = client
        try:
            self.port.reset_input_buffer()
            self._observe_status(self._exchange(f"BP?:{self._tag}"))
            if self._exchange(f"BP:OPEN:{self._tag}") != f"ACK:BP:OPEN:{self._tag}":
                raise P1Error("背板会话未确认")
            self._paired = True
            self.reader = threading.Thread(target=self._read, name=f"{self.profile} RX", daemon=True)
            self.reader.start()
            if not client.all_off() or self.error:
                raise P1Error(self.error or "启动 ALL_OFF 未确认")
            client.enable_p1_blocks()
            self._ready = True
            self._emit('backplane_connected')
        except Exception as exc:
            self._fail(exc)
            self._close_port()
            raise P1Error(self.error) from exc

    def send(self, line, *, deadline=None):
        if not _COMMAND.fullmatch(line):
            return False
        try:
            with self._lock:
                if not self._paired or (line != "ALL_OFF" and not self.ready):
                    return False
                if self.reader is None or not self.reader.is_alive():
                    return False
                if line == "ALL_OFF":
                    self._off_pending = True
                self._write(line, deadline)
            return True
        except Exception as exc:
            self._fail(exc)
            return False

    def _dispatch_common(self, line):
        if line == "ACK:ALL_OFF":
            with self._lock:
                expected, self._off_pending = self._off_pending, False
            if expected:
                self.client.feed_line(line)
            else:
                self._fail("收到未请求的阵列清空回执，需重新连接")
        elif line.startswith(("ERR:BP", "ERR:RX")):
            self._fail(line)
        elif line.startswith("SYNC:"):
            self._emit("external_sync", line=line)
            self._fail("外部操作改变了阵列状态，需重新连接")
        elif not self.client.feed_line(line):
            self._emit("serial_message", line=line)

    def _read(self):
        due = time.monotonic() + self._interval
        pending = None
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if not self._closing and not self.error:
                    if pending is not None and now >= pending:
                        self._fail("背板心跳超时")
                    elif pending is None and now >= due:
                        with self._lock:
                            if not self._closing and not self.error:
                                self._write(f"BP:KEEP:{self._tag}")
                                pending = time.monotonic() + self._ttl
                line = self._readline()
                if self._stop.is_set():
                    return
                if pending is not None and not self._closing and time.monotonic() >= pending:
                    self._fail("背板心跳超时")
                    pending = None
                if not line:
                    continue
                if line.startswith("BP:"):
                    if pending is None:
                        self._fail("非预期背板状态回执")
                        continue
                    pending = None
                    due = time.monotonic() + self._interval
                    try:
                        self._observe_status(line)
                    except P1Error as exc:
                        self._fail(exc)
                else:
                    self._dispatch_common(line)
        except Exception as exc:
            if not self._stop.is_set():
                self._fail(exc)

    def _close_port(self):
        self._stop.set()
        self._ready = self._paired = False
        try:
            if self.port.is_open:
                self.port.close()
        except Exception as exc:
            self._fail(exc)
            self._released = False
        finally:
            self._closed = True
            if self.reader and self.reader.is_alive():
                self.reader.join(timeout=.5)
                if self.reader.is_alive():
                    self._fail("串口接收线程未退出")
                    self._released = False

    def close(self, *, released=False):
        """Cancel in-flight work, hold the reader open for ALL_OFF, then close."""
        with self._close_lock:
            if self._closed:
                return self._released
            self._closing = True
            try:
                if self._paired:
                    self.client.inhibit("背板会话结束")
                    self._released = bool(released or self.client.all_off())
                    if not self._released:
                        self._fail("断开前 ALL_OFF 未确认")
            except Exception as exc:
                self._fail(exc)
            finally:
                self._close_port()
                self._emit("backplane_closed", released=self._released, error=self.error)
            return self._released
