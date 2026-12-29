"""A detachable audit sink. The recorder, not Tk frame numbers, tags source frames."""
from dataclasses import asdict
import json
from pathlib import Path
import threading
import time

from .region_journal import RegionJournal


class RecordingSegment:
    def __init__(self, directory, detector):
        self.output = Path(directory)
        self.output.mkdir(parents=True, exist_ok=False)
        self.journal = RegionJournal(self.output)
        self.lock = threading.Lock()
        self.opened_ns = time.perf_counter_ns()
        self.video = None
        self.sealed = False
        self.rows = self.scans = self.failures = 0
        self.full_searches = self.missing_field_checks = 0
        self.manifest = dict(schema='dmf_continuous_clip_v1', control_output=False,
            arrival_evaluated=False, same_frame_groups=detector.same_frame_groups,
            auto_move=getattr(detector,'auto_move',False) is True,
            regions=[asdict(r) for r in detector.regions.values()],
            inspection_enabled=detector.inspection_enabled,
            task_period_s=detector.task_period_s,max_task_age_s=detector.max_task_age_s,
            model_manifest=getattr(detector.predictor, 'manifest', {}),
            continuous_session=str(detector.output))

    def _matches(self, packet):
        timing = packet.timing
        if (self.sealed or not timing or not timing.recording_path or
                (timing.receive_perf_counter_ns or 0) < self.opened_ns):
            return False
        if self.video is None:
            self.video = timing.recording_path
        return self.video == timing.recording_path

    def region(self, packet, row, relative, mask):
        with self.lock:
            if not self._matches(packet):
                return
            path = self.journal.mask(relative, mask) if mask is not None else ''
            self.journal.csv.append('regions', dict(row, mask_path=path))
            self.rows += 1
            self.scans += int(row['kind'] == 'rolling_inspection')
            self.failures += bool(row['error'] and row['error']!='stale_input')

    def append(self, packet, table, row):
        with self.lock:
            if self._matches(packet):
                if table=='events' and row['event']=='field_search':self.full_searches+=1
                if table=='events' and row['event']=='field_not_located':self.missing_field_checks+=1
                self.journal.csv.append(table, row)

    def seal(self):
        with self.lock:
            self.sealed = True

    def finish(self, video):
        self.seal()
        self.journal.close()
        errors = [self.journal.error] if self.journal.error else []
        if not self.rows and not self.manifest['auto_move']:
            errors.append('no_detection_on_recording')
        if self.failures:
            errors.append('failed_region_frames')
        if self.video and Path(self.video) != Path(video):
            errors.append('recording_path_mismatch')
        self.manifest.update(scan_completed=self.scans, task_rows=self.rows,
                             whole_field_searches=self.full_searches,field_not_located_checks=self.missing_field_checks,
                             video=self.video, errors=errors)
        (self.output/'manifest.json').write_text(json.dumps(self.manifest, indent=2), encoding='utf8')
        return errors
