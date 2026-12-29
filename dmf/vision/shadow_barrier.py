"""Chapter 3 synchronous shadow step. No I/O, electrode commands or resource release.

Inputs must come from a registered, versioned geometry/identity evaluator. An
estimated copper contour or a pixel ROI alone cannot supply this contract.
"""
from dataclasses import dataclass
from enum import Enum
from itertools import combinations
from uuid import uuid4

from .contact_geometry import validate_routes


class Contact(Enum):
    NONE = "not_in_contact"
    UNCERTAIN = "boundary_uncertain"
    SUFFICIENT = "sufficient"


@dataclass(frozen=True)
class Step:
    context: str
    epoch: int
    registration: str
    rule: str
    routes: tuple[tuple[str, tuple[int, int, int]], ...]
    waiting: frozenset[str]

    @property
    def movers(self):
        return frozenset(name for name, _ in self.routes)


@dataclass(frozen=True)
class Evidence:
    droplet: str
    contact: Contact
    occupied: frozenset[int]  # all mask-covered electrodes, including the tail
    influence: frozenset[int]  # conservative swept/next-excitation safety envelope
    trusted: bool  # identity, mask extent and geometry checked on THIS frame
    step: Step
    sdk: int
    received_ns: int


@dataclass(frozen=True)
class Frame:
    step: Step
    sdk: int
    received_ns: int
    drops: tuple[Evidence, ...]  # same source frame only, including waiting droplets
    free_next: frozenset[int]  # proposed resource releases, not a command
    transaction_idle: bool
    permit: bool  # dry-run interlock input; never an output authorization


@dataclass(frozen=True)
class Event:
    kind: str
    event_id: str
    context: str
    epoch: int
    sdk: int | None
    received_ns: int | None
    decision_ns: int
    droplet: str | None
    reason: str


class ShadowBarrier:
    MAX_AGE_NS = 250_000_000
    MAX_GAP_NS = 180_000_000
    MIN_SPAN_NS = 250_000_000
    MIN_FRAMES = 5

    def __init__(self, step: Step, *, start_ns: int, timeout_ns: int):
        validate_routes([r for _, r in step.routes])
        if (not step.context or not step.registration or not step.rule or not step.movers
                or len(step.routes) != len(step.movers) or not all(step.movers | step.waiting)
                or step.movers & step.waiting or timeout_ns <= 0):
            raise ValueError("a versioned, bounded movement step with disjoint IDs is required")
        self.step = step
        self.start = self.now = start_ns
        self.deadline = start_ns + timeout_ns
        self.last = None
        self._source = None
        self.streak = {}
        self.confirmed = set()
        self.events: list[Event] = []
        self.ready = self.paused = False
        self.reason = "awaiting_evidence"

    def _emit(self, kind, reason, droplet=None):
        sdk, received = self._source or (None, None)
        self.events.append(Event(kind, uuid4().hex, self.step.context, self.step.epoch,
                                 sdk, received, self.now, droplet, reason))

    def _revoke_group(self, reason):
        if self.ready:
            self._emit("GroupRevoked", reason)
        self.ready = False
        self.reason = reason

    def _clear(self, reason):
        for name in sorted(self.confirmed):
            self._emit("ConfirmationRevoked", reason, name)
        self.confirmed.clear()
        self.streak.clear()
        self._revoke_group(reason)

    def _pause(self, reason):
        self._clear(reason)
        self.paused = True
        self._emit("ProtectivePause", reason)

    def tick(self, *, now_ns):
        """Caller must also tick on silence; a paused step cannot be resumed."""
        self._source = None
        if self.paused:
            return
        if now_ns < self.now:
            self._pause("clock_regressed")
            return
        self.now = now_ns
        if now_ns >= self.deadline:
            self._pause("step_deadline")
        elif self.last and now_ns-self.last[1] > self.MAX_AGE_NS:
            self._clear("evidence_expired")

    def withdraw(self, reason, *, now_ns, terminal=False):
        self.tick(now_ns=now_ns)
        if not self.paused:
            if terminal:self._pause(reason)
            else:self._clear(reason)

    def observe(self, frame: Frame, *, now_ns):
        # SDK adjacency is checked on collection times, not on processing times.
        if self.paused:
            return
        self._source = None
        if now_ns < self.now or now_ns >= self.deadline:
            self.tick(now_ns=now_ns)
            return
        self.now = now_ns
        if frame.step != self.step:
            self._pause("step_or_epoch_changed")
            return
        self._source = frame.sdk, frame.received_ns
        if frame.sdk < 0 or frame.received_ns < self.start or not 0 <= now_ns-frame.received_ns <= self.MAX_AGE_NS:
            self._clear("invalid_capture_time")
            return
        if self.last:
            sdk, received = self.last
            if self.confirmed and now_ns-received > self.MAX_AGE_NS:
                self._clear("previous_confirmation_expired")
            if frame.sdk <= sdk or frame.received_ns <= received:
                self._clear("duplicate_or_old_frame")
                return
            if frame.sdk != sdk+1 or frame.received_ns-received > self.MAX_GAP_NS:
                self._clear("observation_gap")
        self.last = frame.sdk, frame.received_ns
        by_id = {d.droplet: d for d in frame.drops}
        if len(by_id) != len(frame.drops) or by_id.keys() != self.step.movers | self.step.waiting:
            self._clear("roster_missing_or_ambiguous")
            return
        if any(d.step != self.step or (d.sdk,d.received_ns) != self._source for d in frame.drops):
            self._clear("mixed_step_or_source_frame")
            return
        if frame.transaction_idle is not True or frame.permit is not True:
            self._clear("transaction_or_interlock")
            return
        envelopes = []
        next_cells = {name: r[2] for name, r in self.step.routes}
        for d in frame.drops:
            if (d.trusted is not True or not d.occupied or not d.influence or
                    (d.droplet in next_cells and next_cells[d.droplet] not in d.influence)):
                self._clear("identity_or_occupancy_unknown")
                return
            envelope = d.occupied | d.influence
            if any(not 1 <= cell <= 420 for cell in envelope | frame.free_next):
                self._clear("invalid_electrode")
                return
            if envelope & frame.free_next:
                self._clear("resource_not_clear")
                return
            envelopes.append(envelope)
        if any(a & b for a, b in combinations(envelopes, 2)):
            self._clear("overlapping_safety_envelopes")
            return
        for name in sorted(self.step.movers):
            if by_id[name].contact is not Contact.SUFFICIENT:
                self.streak.pop(name, None)
                if name in self.confirmed:
                    self.confirmed.remove(name)
                    self._emit("ConfirmationRevoked", "lost_contact", name)
                continue
            n, start = self.streak.get(name, (0, frame.received_ns))
            if not n:
                self._emit("FirstContact", "start_of_contact_run", name)
            self.streak[name] = n+1, start
            if n+1 >= self.MIN_FRAMES and frame.received_ns-start >= self.MIN_SPAN_NS and name not in self.confirmed:
                self.confirmed.add(name)
                self._emit("ConfirmedContact", "continuous_contact", name)
        if self.confirmed != self.step.movers:
            self._revoke_group("awaiting_movers")
        elif not self.ready:
            self.ready = True
            self.reason = "all_confirmed_same_frame"
            self._emit("GroupReady", self.reason)
