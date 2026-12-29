"""P2H1 application data. There is deliberately no editable ITO setpoint."""
from __future__ import annotations

import binascii
from dataclasses import asdict, dataclass
import re

from .p1_link import P1Error, P1Status

PROFILE = "P2H1"
MIN_V, MAX_V = 40, 360
MIN_HZ, MAX_HZ = 100, 1000
FAULTS = (
    "无", "硬件过压许可撤销", "低压电源许可丢失", "参考或 ADC 异常", "采样超时",
    "升压或调压超时", "两路偏差过大", "控制会话超时", "时钟或看门狗异常，须检修",
    "输出超过软件限值", "调节无有效反馈", "输出请求与回读不符", "串口数据损坏",
)
STATES = {"OFF": "请求已关", "RAMP": "升压中", "TUNE": "调压中", "RUN": "双路运行", "FAULT": "故障锁存"}
RESULTS = {
    "OK": "已受理", "RANGE": "参数超出范围", "STATE": "当前状态不允许此操作",
    "INTERLOCK": "启动或复位条件未满足", "MATRIX": "先清空选通并等待事务结束",
    "CHANGED": "状态已改变，请重新确认",
}
_PROBE = re.compile(
    r"BP:P2H1:([0-9A-F]{8}):PG5=([01]):PG12=([01]):OVP=([01]):"
    r"F=([0-9A-F]{2}):SCAN_OK=([01]):HV=PAIR"
)


class PowerProbe(P1Status):
    @property
    def pins_ok(self):
        return self.pg5 and self.pg12 and self.ovp_ok and not self.faults

    @classmethod
    def parse(cls, line, expected_tag):
        m = _PROBE.fullmatch(line)
        if not m or m[1] != expected_tag or int(m[5], 16) >= len(FAULTS):
            raise P1Error("未匹配本次 P2H1 双路控制查询")
        return cls(m[2] == "1", m[3] == "1", m[4] == "1", int(m[5], 16), m[6] == "1")

    def display(self):
        return f"PG5={int(self.pg5)}  PG12={int(self.pg12)}  OVP_OK={int(self.ovp_ok)}"


@dataclass(frozen=True)
class Setpoint:
    bus: int
    hz: int

    def __post_init__(self):
        if type(self.bus) is not int or not MIN_V <= self.bus <= MAX_V or self.bus % 2:
            raise ValueError(f"主母线请输入 {MIN_V}–{MAX_V} V 的偶数，顶板自动取一半")
        if type(self.hz) is not int or not MIN_HZ <= self.hz <= MAX_HZ:
            raise ValueError(f"激励频率请输入 {MIN_HZ}–{MAX_HZ} Hz 的整数")

    @property
    def ito_v(self):
        return self.bus // 2


def _frame(body):
    crc = binascii.crc_hqx(body.encode("ascii"), 0xffff)
    return f"{body}*{crc:04X}"


def encode(tag, serial, op, revision=0, target=None):
    if op not in ("POLL", "START", "TUNE", "RESET"):
        raise P1Error("未定义的双路指令")
    if (op in ("START", "TUNE")) != isinstance(target, Setpoint):
        raise P1Error("参数与双路指令不匹配")
    if not (0 < serial <= 0xffffffff and 0 <= revision <= 0xffffffff):
        raise P1Error("会话序号超出范围")
    values = f"{target.bus}:{target.hz}" if target else "0:0"
    return _frame(f"HV:{tag}:{serial:08X}:{op}:{revision:08X}:{values}")


@dataclass(frozen=True)
class PowerStatus:
    result: str
    revision: int
    state: str
    fault: int
    bus: int
    hz: int
    main_mv: int
    ito_mv: int
    main_dac: int
    ito_dac: int
    ref_mv: int
    valid: bool
    ready: bool
    bridge: bool
    pins: int
    age: int
    clear: bool

    @classmethod
    def parse(cls, line, tag, serial):
        body, _, _ = line.partition("*")
        if not line.isascii() or len(line) > 126 or _frame(body) != line:
            raise P1Error("双路回读校验失败")
        f = body.split(":")
        if (len(f) != 20 or f[:3] != ["HV", tag, f"{serial:08X}"] or f[3] not in RESULTS or
                not re.fullmatch("[0-9A-F]{8}", f[4]) or f[5] not in STATES):
            raise P1Error("双路回读会话、序号或字段异常")
        if any(not re.fullmatch(r"0|[1-9][0-9]{0,9}", x) for x in f[6:]):
            raise P1Error("双路回读含非法数值")
        if any(f[i] not in ("0", "1") for i in (14, 15, 16, 19)):
            raise P1Error("双路回读标记异常")
        s = cls(f[3], int(f[4], 16), f[5], *map(int, f[6:14]), f[14] == "1",
                f[15] == "1", f[16] == "1", int(f[17]), int(f[18]), f[19] == "1")
        s._check()
        return s

    @property
    def energized(self):
        return self.state in ("RAMP", "TUNE", "RUN")

    @property
    def digital(self):
        return PowerProbe(bool(self.pins & 1), bool(self.pins & 2), bool(self.pins & 4),
                          self.fault, self.state in ("OFF", "RUN"))

    def _check(self):
        if (self.fault >= len(FAULTS) or bool(self.fault) != (self.state == "FAULT")
                or self.bridge != (self.state == "RUN") or self.pins > 7
                or self.main_dac > 3840 or self.ito_dac > 3840 or self.ref_mv > 65535
                or self.main_mv > 1060000 or self.ito_mv > 710000 or self.age > 0xffffffff
                or (self.valid and (not 3100 <= self.ref_mv <= 3500 or self.age >= 50))
                or (self.ready and (not self.valid or self.pins != 7 or self.energized or
                                    max(self.main_mv, self.ito_mv) >= 5000))):
            raise P1Error("电压、参考或保护状态不一致")
        if self.energized:
            try:
                Setpoint(self.bus, self.hz)
            except ValueError as exc:
                raise P1Error("背板回传的目标不合法") from exc
            if (not self.valid or self.pins != 7 or self.main_mv >= 380000 or self.ito_mv >= 190000):
                raise P1Error("高压运行许可或采样异常")
            if self.state == "RUN":
                # Match the F407 run guard. This rejects inconsistent reports,
                # it is not a second physical voltage measurement.
                bus, paired, target = self.main_mv, 2 * self.ito_mv, 1000 * self.bus
                if max(abs(bus - target), abs(paired - target), abs(bus - paired)) > target // 16:
                    raise P1Error("运行回读偏差过大")
        elif self.bus or self.hz or self.main_dac or self.ito_dac:
            raise P1Error("已关断状态仍有非零输出指令")

    def verify_request(self, op, target, revision):
        if op == "POLL":
            if self.result != "OK":
                raise P1Error("背板没有确认状态查询")
            return
        if self.result != "OK":
            return
        expected = {"START": "RAMP", "TUNE": "TUNE", "RESET": "OFF"}[op]
        if (self.revision != ((revision + 1) & 0xffffffff) or self.state != expected or
                (target and (self.bus, self.hz) != (target.bus, target.hz))):
            raise P1Error("操作回执与对应的双路指令不符")

    def can_request(self, op, revision, target=None):
        if revision != self.revision:
            raise P1Error(RESULTS["CHANGED"])
        if not self.clear:
            raise P1Error(RESULTS["MATRIX"])
        if not self.valid or self.pins != 7:
            raise P1Error(RESULTS["INTERLOCK"])
        if op == "RESET":
            if self.state == "FAULT" and self.ready and self.fault != 8 and target is None:
                return
        elif isinstance(target, Setpoint):
            if self.state == "OFF" and self.ready and op == "START":
                return
            if self.state == "RUN" and op == "TUNE" and target.hz == self.hz and target.bus != self.bus:
                return
        raise P1Error(RESULTS["STATE"])

    def fields(self):
        values = asdict(self)
        if not self.valid:
            for key in ("main_mv", "ito_mv", "ref_mv"):
                values[key] = ""
        return dict(values, ito_target_v=self.bus // 2, **asdict(self.digital),
                    scan_ok=self.digital.scan_ok)
