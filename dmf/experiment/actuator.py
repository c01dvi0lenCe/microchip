"""Mode-gated AM adapter; electrical ACK and visual confirmation stay separate."""
from dataclasses import dataclass
import time

from controllers.electrode_transaction import ElectrodeTransactionClient
from controllers.p1_link import BAUD, P1Link

# Compatibility for offline instrumentation. Both entry points now use one waiter.
DeadlineTransactionClient = ElectrodeTransactionClient


class SerialTransport:
    """Only constructed for an explicitly enabled physical experiment."""

    def __init__(self, config):
        import serial

        cfg = self.config = config["serial"]
        if cfg["baudrate"] != BAUD:
            raise ValueError(f"P1M1 requires {BAUD} baud")
        self.closed = False
        self.deadline = None
        self.error = ""
        self.last_command_sent = self._released = False
        self._observer = config.get("_transaction_observer")
        self.emergency = config.get("_emergency", lambda: False)
        if self.emergency():
            raise InterruptedError("experiment stop requested")
        self.port = serial.Serial(cfg["port"], BAUD, timeout=.025, write_timeout=cfg["ack_timeout_s"])
        self.link = P1Link(self.port, notify=self._link_event)
        self.client = ElectrodeTransactionClient(
            self._send,
            ack_timeout_s=cfg["ack_timeout_s"],
            max_retries=cfg["max_retries"],
            event_observer=self._observe_transaction,
            deadline_provider=lambda: self.deadline or float("inf"),
            cancelled=lambda: self.emergency() or bool(self.error),
        )
        self.link.connect(self.client)
        self._released = True

    def _link_event(self, event):
        if event["event"] == "state_unknown":
            self.error = event["error"]
        if self._observer:
            self._observer(event)

    def _send(self, line):
        if line != "ALL_OFF" and (self.emergency() or self.error):
            return False
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return False
        ok = self.link.send(line, deadline=self.deadline)
        self.last_command_sent |= ok
        return ok

    def apply(self, changes):
        self._released = False
        self.last_command_sent = False
        self.last_applied_monotonic_ns = None
        self.last_applied_perf_counter_ns = None
        self.last_request_id = ""
        self.last_requested_perf_counter_ns = None
        self.deadline = time.monotonic() + self.config["command_timeout_s"]
        result = self.client.apply_changes(changes)
        self.last_communication_retries = max(0, result.attempts - 1)
        accepted = result.applied and not self.error
        if not accepted:
            self.last_applied_monotonic_ns = None
            self.last_applied_perf_counter_ns = None
        return result.sequence, accepted, self.error or result.error

    def _observe_transaction(self, event):
        if event["event"] == "transaction_requested":
            self.last_request_id = event["request_id"]
            self.last_requested_perf_counter_ns = event["host_perf_counter_ns"]
        elif event["event"] == "applied" and event["request_id"] == self.last_request_id:
            # Always report the matched reply's receive timestamp.
            self.last_applied_monotonic_ns = event["host_monotonic_ns"]
            self.last_applied_perf_counter_ns = event["host_perf_counter_ns"]
        if self._observer is not None:
            self._observer(event)

    def release(self):
        self.last_command_sent = False
        self.deadline = time.monotonic() + self.config["command_timeout_s"]
        self._released = self.client.all_off()
        return self._released

    def close(self):
        if not self.closed:
            self.closed = True
            self.deadline = time.monotonic() + self.config["command_timeout_s"]
            self._released = self.link.close(released=self._released)
        return self._released


@dataclass(frozen=True)
class CommandResult:
    command_id: int | str = ''
    sent: bool = False
    accepted: bool = True
    error: str = ''
    changes: dict | None = None
    request_id: str = ''
    applied_monotonic_ns: int | None = None
    applied_perf_counter_ns: int | None = None
    requested_perf_counter_ns: int | None = None
    communication_retries: int = 0
    simulated: bool = False


class AMActuator:
    """Gate physical transport construction and keep release separate from run success."""

    def __init__(self, mode, config, transport_factory=SerialTransport):
        if mode not in {"offline", "dry_run", "experiment"}:
            raise ValueError("invalid mode")
        if mode == "experiment" and config.get("enable_am_output") is not True:
            raise ValueError("AM output is not explicitly enabled")
        self.mode = mode
        self.active = None
        self.counter = 0
        self.transport = transport_factory(config) if mode == "experiment" else None

    @property
    def transport_error(self) -> str:
        error = getattr(self.transport, "error", "")
        return error if isinstance(error, str) else ""

    def _stamp(self, name):
        value = getattr(self.transport, name, None)
        return value if type(value) is int else None

    def execute(self, decision):
        # A silent hold/arrival must not report success after loss of the link.
        if self.transport_error:
            return CommandResult(accepted=False, error=self.transport_error)
        target = decision.target
        if target is None:
            return CommandResult(simulated=self.transport is None)
        if type(target) is not int or not 1 <= target <= 400:
            raise ValueError("invalid core target")
        changes = {target: 1}
        if self.active is not None and self.active != target:
            changes[self.active] = 0
        self.counter += 1
        if self.transport is None:
            self.active = target
            return CommandResult(self.counter, changes=changes, simulated=True)

        cid, accepted, error = self.transport.apply(changes)
        if self.transport_error:
            accepted, error = False, self.transport_error
        if accepted:
            self.active = target
        request = getattr(self.transport, "last_request_id", "")
        return CommandResult(
            command_id=cid,
            sent=bool(getattr(self.transport, "last_command_sent", True)),
            accepted=accepted,
            error=error,
            changes=changes,
            request_id=request if isinstance(request, str) else "",
            applied_monotonic_ns=self._stamp("last_applied_monotonic_ns") if accepted else None,
            applied_perf_counter_ns=self._stamp("last_applied_perf_counter_ns") if accepted else None,
            requested_perf_counter_ns=self._stamp("last_requested_perf_counter_ns"),
            communication_retries=self._stamp("last_communication_retries") or 0,
        )

    def close(self):
        if self.transport is None:
            return CommandResult("ALL_OFF", changes={}, simulated=True)
        try:
            ok = self.transport.release()
        finally:
            self.transport.close()
        return CommandResult(
            "ALL_OFF",
            sent=bool(getattr(self.transport, "last_command_sent", True)),
            accepted=bool(ok),
            error="" if ok else "ALL_OFF acknowledgement failed",
            changes={},
        )
