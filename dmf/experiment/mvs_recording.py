"""Recording-only sequential SDK producer, latest preview slot and bounded raw FIFO."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Condition, Event, Lock, Thread
import time
import weakref


@dataclass(frozen=True)
class RawFrame:
    # Owned immutable memory. No ctypes objects from the SDK pool may cross this boundary.
    pixels: bytes
    metadata: dict
    encode_width: int
    encode_height: int
    _lock: object = field(default_factory=Lock, init=False, repr=False, compare=False)
    _cached_bgr: object = field(default=None, init=False, repr=False, compare=False)

    def bgr(self, convert, pixels):
        # Encoder and preview may request the same Bayer frame concurrently.
        # Share its owned conversion only while a consumer holds it.
        with self._lock:
            image=self._cached_bgr() if self._cached_bgr is not None else None
            if image is None:
                m=self.metadata
                image=convert(m['width'],m['height'],m['pixel_type'],self.pixels,pixels)
                image.flags.writeable=False
                object.__setattr__(self,'_cached_bgr',weakref.ref(image))
            return image


class RecordingPump:
    """One SDK buffer reader; one encoder; no SDK start/stop calls from either.

    The byte and frame caps include the current encoder input. At 5472x3648
    Bayer8, 384 MiB holds at most twenty owned inputs. The producer and latest-only
    preview can temporarily retain another frame each; preview conversion is
    outside the FIFO. Full FIFO rejects the arriving frame, never evicts an
    accepted one and never blocks the SDK reader on encoder/disk latency.
    """
    def __init__(self, grab, encode, journal, byte_limit, frame_limit, *, prepare=None, workers=4):
        self.grab, self.encode, self.journal = grab, encode, journal
        self.byte_limit, self.frame_limit = byte_limit, frame_limit
        self.prepare = prepare
        self.pool = (ThreadPoolExecutor(workers, thread_name_prefix='avi-compress')
                     if prepare is not None else None)
        self.condition = Condition()
        self.stop = Event()
        self.pending = deque()
        self.nbytes = self.nframes = 0
        self.latest = None
        self.input_closed = False
        self.encoder_error = self.audit_error = self.capture_error = ''
        self.reader = Thread(target=self._capture, name='mvs-record-capture', daemon=True)
        self.writer = Thread(target=self._write, name='mvs-record-encoder', daemon=True)

    def start(self):
        self.writer.start()
        self.reader.start()

    def _capture(self):
        try:
            while not self.stop.is_set():
                try:
                    frame = self.grab(.10, self.journal)
                except TimeoutError:
                    continue
                with self.condition:
                    replaced = self.latest is not None
                    self.latest = frame
                    if self.encoder_error:
                        loss = 'encoder_unavailable'
                    elif (self.nbytes + len(frame.pixels) > self.byte_limit or
                          self.nframes >= self.frame_limit):
                        loss = 'raw_queue_overflow'
                    else:
                        loss = None
                        # Admit before submitting: the executor cannot build a second,
                        # unbounded queue. Future results are consumed in capture order.
                        result = self.pool.submit(self.prepare, frame) if self.pool else None
                        self.pending.append((frame, result))
                        self.nbytes += len(frame.pixels)
                        self.nframes += 1
                    self.condition.notify_all()
                if loss:
                    self.journal.record_loss(frame.metadata, loss)
                if replaced:
                    self.journal.record_preview_replacement()
                del frame
        except Exception as exc:
            with self.condition:
                self.capture_error = str(exc) or type(exc).__name__
                self.condition.notify_all()

    def _write(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending or self.input_closed)
                if not self.pending:
                    return
                frame, result = self.pending.popleft()
            try:
                if self.encoder_error:
                    if result and not result.cancel():
                        result.exception()
                    self.journal.record_loss(frame.metadata, 'encoder_unavailable')
                else:
                    try:
                        self.encode(result.result() if result is not None else frame)
                    except Exception as exc:
                        with self.condition:
                            self.encoder_error = str(exc) or type(exc).__name__
                        self.journal.record_loss(frame.metadata, 'encoder_input_failed')
                    else:
                        # A journal failure here is NOT a missing encoder input.
                        self.journal.add_frame(dict(frame.metadata,
                            input_completed_monotonic_ns=time.monotonic_ns()))
            except Exception as exc:
                self.audit_error = self.audit_error or str(exc) or type(exc).__name__
            finally:
                with self.condition:
                    self.nbytes -= len(frame.pixels)
                    self.nframes -= 1
                del frame, result

    def preview(self, timeout_s):
        with self.condition:
            self.condition.wait_for(
                lambda: self.latest is not None or self.capture_error or self.input_closed,
                timeout=max(0, timeout_s))
            if self.capture_error:
                raise RuntimeError(self.capture_error)
            if self.latest is None:
                raise TimeoutError('MVS recording has not delivered a new preview frame')
            frame, self.latest = self.latest, None
            return frame

    def finish(self):
        # A Get already in flight is resolved before the capture boundary closes.
        self.stop.set()
        if self.reader.ident is not None:
            self.reader.join()
        with self.condition:
            self.latest = None
            self.input_closed = True
            self.condition.notify_all()
        if self.writer.ident is not None:
            self.writer.join()
        if self.pool:
            self.pool.shutdown(wait=True)
        return '; '.join(filter(None, (self.capture_error, self.encoder_error, self.audit_error)))
