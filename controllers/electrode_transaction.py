"""Reliable atomic electrode transactions for the STM32 serial protocol."""

from __future__ import annotations

from dataclasses import dataclass
import secrets
from numbers import Integral
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dmf.recording import clock_stamp


@dataclass(frozen=True)
class TransactionResult:
    sequence: int
    attempts: int
    applied: bool
    error: str = ""


class ElectrodeTransactionClient:
    """Send one delta batch and wait until firmware reports frame application.

    ``ACK:<sequence>:APPLIED`` confirms only the electrical frame swap. Droplet
    arrival remains a separate vision-controller decision.
    """

    def __init__(
        self,
        send_line: Callable[[str], bool],
        *,
        electrode_count: int = 420,
        ack_timeout_s: float = 0.35,
        max_retries: int = 2,
        initial_sequence: int | None = None,
        event_observer: Callable[[dict], None] | None = None,
        deadline_provider: Callable[[], float] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ):
        self._send_line = send_line
        self._deadline_provider = deadline_provider
        self._cancelled = cancelled
        self._inhibited = ""
        self._p1_blocks = False
        self.electrode_count = electrode_count
        self.ack_timeout_s = ack_timeout_s
        self.max_retries = max_retries
        self._next_sequence = initial_sequence or (secrets.randbelow(0x7FFFFFFE) + 1)
        self._condition = threading.Condition()
        self._messages: list[str] = []
        self._transaction_lock = threading.Lock()
        self.event_observer = event_observer
        self.observer_error = ''
        self._message_times = []
        self._matched_time = None
        self._request_id = ''
        self._sequence = ''
        self._attempt = 0

    def inhibit(self, reason: str) -> None:
        """Cancel this session immediately. ALL_OFF may still be sent and acknowledged."""
        with self._condition:
            self._inhibited = self._inhibited or reason or "session ended"
            self._condition.notify_all()

    def _blocked(self) -> bool:
        if self._sequence == "ALL_OFF":
            return False
        return bool(self._inhibited or (self._cancelled and self._cancelled()))

    def _emit(self, event, *, stamp=None, **fields):
        payload = dict(event=event, **(stamp or clock_stamp()),
            request_id=self._request_id, sequence=self._sequence, attempt=self._attempt, **fields)
        if self.event_observer is not None:
            try:
                self.event_observer(payload)
            except Exception as exc:
                # Observability must never prevent electrical release.
                self.observer_error = str(exc)

    def _send_observed(self, line):
        if self._blocked():
            return False
        self._emit('send_requested', line=line)
        try:
            ok = self._send_line(line)
        except Exception as exc:
            self._emit('send_result', line=line, sent=False, error=str(exc))
            if line == 'ALL_OFF':
                self._emit('all_off_failed', error=str(exc))
            raise
        self._emit('send_result', line=line, sent=bool(ok))
        return ok

    def feed_line(self, line: str) -> bool:
        """Route one serial line into the ACK waiter.

        Returns ``True`` when the line belongs to the transaction protocol so
        the caller can avoid presenting routine ACK traffic as device output.
        """

        line = line.rstrip("\r\n")
        if not (line.startswith("ACK:") or line.startswith("ERR:")):
            return False
        stamp = clock_stamp()
        self._emit('received', stamp=stamp, line=line)
        with self._condition:
            # A new transaction always starts with an empty queue. Unsolicited
            # replies arriving while idle are journalled but cannot be matched.
            if not self._transaction_lock.locked():
                return True
            self._messages.append(line)
            self._message_times.append(stamp)
            self._condition.notify_all()
        return True

    def apply_changes(self, changes: Mapping[int, int | bool]) -> TransactionResult:
        normalized = self._normalize_changes(changes)
        with self._transaction_lock:
            self._clear_messages()
            sequence = self._next_sequence
            if not 1 <= sequence <= 0xFFFFFFFF:
                return TransactionResult(sequence, 0, False, "sequence exhausted; require ALL_OFF")
            self._next_sequence += 1
            self._request_id = uuid.uuid4().hex
            self._sequence = sequence
            self._attempt = 0
            self._emit('transaction_requested', changes=normalized)
            try:
                result = self._apply_sequence(sequence, normalized)
                if self._blocked():
                    result = TransactionResult(sequence, result.attempts, False, self._inhibited or "cancelled")
            except Exception as exc:
                self._emit('transaction_failed', changes=normalized, error=str(exc))
                raise
            self._emit('applied' if result.applied else 'transaction_failed',
                stamp=self._matched_time if result.applied else None,
                changes=normalized, error=result.error)
            return result

    def all_off(self) -> bool:
        with self._transaction_lock:
            self._clear_messages()
            self._request_id = uuid.uuid4().hex
            self._sequence = 'ALL_OFF'
            self._attempt = 0
            self._emit('all_off_requested')
            for attempt in range(1, self.max_retries + 2):
                self._attempt = attempt
                cursor = self._message_cursor()
                if not self._send_observed("ALL_OFF"):
                    continue
                response = self._wait_for(
                    cursor,
                    lambda line: line == "ACK:ALL_OFF" or line.startswith("ERR:"),
                )
                if response == "ACK:ALL_OFF":
                    self._next_sequence = 1
                    self._emit('all_off_confirmed', stamp=self._matched_time)
                    return True
            self._emit('all_off_failed', error='ALL_OFF acknowledgement failed')
            return False

    def enable_p1_blocks(self):
        """Called once after the matching P1 handshake, before the first update."""
        if self.electrode_count == 420:
            self._p1_blocks = True

    def _updates(self, changes):
        if not self._p1_blocks or len(changes) <= 21:
            for electrode, value in sorted(changes.items()):
                yield f"SET:{electrode}", str(value)
            return
        # One mask and one value per 20 logical IDs. The last group is
        # 401..420, not a physical row. An unmasked address is left untouched.
        blocks = {}
        for electrode, value in changes.items():
            group, offset = divmod(electrode - 1, 20)
            mask, bits = blocks.get(group, (0, 0))
            blocks[group] = mask | (1 << offset), bits | (value << offset)
        for group, (mask, bits) in sorted(blocks.items()):
            yield f"BLOCK:{group}", f"{mask:05X}:{bits:05X}"

    def _apply_sequence(self, sequence: int, changes: dict[int, int]) -> TransactionResult:
        last_error = "ACK timeout"
        for attempt in range(1, self.max_retries + 2):
            self._attempt = attempt
            if self._blocked():
                return TransactionResult(sequence, attempt, False, self._inhibited or "cancelled")
            begin_cursor = self._message_cursor()
            if not self._send_observed(f"BEGIN:{sequence}"):
                last_error = "serial send failed"
                continue

            begin_reply = self._wait_for(
                begin_cursor,
                lambda line: self._is_sequence_stage(line, sequence, {"BEGIN", "QUEUED", "APPLIED"})
                or line.startswith("ERR:"),
            )
            if begin_reply is None:
                last_error = "BEGIN acknowledgement timeout"
                continue
            if begin_reply == f"ACK:{sequence}:APPLIED":
                return TransactionResult(sequence, attempt, True)
            if begin_reply == f"ACK:{sequence}:QUEUED":
                queued_reply = self._wait_for(
                    begin_cursor,
                    lambda line: line == f"ACK:{sequence}:APPLIED" or line.startswith("ERR:"),
                )
                if queued_reply == f"ACK:{sequence}:APPLIED":
                    return TransactionResult(sequence, attempt, True)
                last_error = queued_reply or "queued APPLIED acknowledgement timeout"
                continue
            if begin_reply.startswith("ERR:"):
                last_error = begin_reply
                continue

            sent_all = True
            for prefix, payload in self._updates(changes):
                set_cursor = self._message_cursor()
                if not self._send_observed(f"{prefix}:{payload}"):
                    sent_all = False
                    last_error = f"{prefix} send failed"
                    break
                expected = f"ACK:{sequence}:{prefix}"
                set_reply = self._wait_for(
                    set_cursor,
                    lambda line, ack=expected: line == ack
                    or line.startswith("ERR:"),
                )
                if set_reply != expected:
                    sent_all = False
                    last_error = set_reply or f"{prefix} acknowledgement timeout"
                    break
            if not sent_all:
                continue

            commit_cursor = self._message_cursor()
            if not self._send_observed(f"COMMIT:{sequence}"):
                last_error = "COMMIT send failed"
                continue
            commit_reply = self._wait_for(
                commit_cursor,
                lambda line: line == f"ACK:{sequence}:APPLIED" or line.startswith("ERR:"),
            )
            if commit_reply == f"ACK:{sequence}:APPLIED":
                return TransactionResult(sequence, attempt, True)
            last_error = commit_reply or "APPLIED acknowledgement timeout"

        return TransactionResult(sequence, self.max_retries + 1, False, last_error)

    def _wait_for(self, cursor: int, predicate: Callable[[str], bool]) -> str | None:
        deadline = time.monotonic() + self.ack_timeout_s
        if self._deadline_provider:
            deadline = min(deadline, self._deadline_provider())
        with self._condition:
            while True:
                if self._blocked() or (self._deadline_provider and time.monotonic() >= deadline):
                    return None
                for index in range(cursor, len(self._messages)):
                    line = self._messages[index]
                    if predicate(line):
                        self._matched_time = self._message_times[index]
                        return line
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                cursor = len(self._messages)
                self._condition.wait(min(.05, remaining) if self._cancelled else remaining)

    def _message_cursor(self) -> int:
        with self._condition:
            return len(self._messages)

    def _clear_messages(self) -> None:
        with self._condition:
            self._messages.clear()
            self._message_times.clear()
            self._matched_time = None

    def reset_sequence(self, sequence: int = 1) -> None:
        if type(sequence) is not int or not 1 <= sequence <= 0xFFFFFFFF:
            raise ValueError("sequence must be a positive uint32")
        with self._transaction_lock:
            self._next_sequence = sequence
            self._clear_messages()

    @staticmethod
    def _is_sequence_stage(line: str, sequence: int, stages: set[str]) -> bool:
        parts = line.split(":")
        return (
            len(parts) == 3
            and parts[0] == "ACK"
            and parts[1] == str(sequence)
            and parts[2] in stages
        )

    def _normalize_changes(self, changes: Mapping[int, int | bool]) -> dict[int, int]:
        normalized: dict[int, int] = {}
        for electrode_id, state in changes.items():
            if isinstance(electrode_id, bool) or not isinstance(electrode_id, Integral) or not 1 <= electrode_id <= self.electrode_count:
                raise ValueError(f"electrode id must be in 1..{self.electrode_count}")
            if state not in (0, 1, False, True):
                raise ValueError("electrode state must be 0 or 1")
            normalized[int(electrode_id)] = 1 if state else 0
        return normalized
