"""Common P1 event file for the operator and the single-droplet experiment."""
from datetime import datetime
from pathlib import Path
import secrets

from dmf.recording import AsyncCsvLog, ElectrodeEventStream, EVENT_FIELDS, event_row

P1_FIELDS = ('profile', 'session', 'pg5', 'pg12', 'ovp_ok', 'faults', 'scan_ok',
             'released', 'confirmed_count')


class P1Journal:
    @classmethod
    def operator(cls, directory=None):
        root = Path(directory) if directory else Path.home() / 'DMF' / 'P1'
        root.mkdir(exist_ok=True, parents=True)
        name = datetime.now().strftime("P1_%Y%m%d_%H%M%S_") + secrets.token_hex(4)
        return cls(root / (name + ".csv"))

    def __init__(self, path):
        self.path = Path(path)
        self._session = {}
        self._state = ElectrodeEventStream()
        self._state.subscribe(self._record)
        self.log = AsyncCsvLog({'p1': (self.path, EVENT_FIELDS + P1_FIELDS)})

    @property
    def error(self):
        return self.log.error

    def append(self, event):
        self._state.emit(event)

    def _record(self, event):
        # Called under the stream lock. Only a confirmed full matrix is countable.
        if event['event'] == 'initial_state':
            return
        if 'session' in event:
            self._session = {k: event[k] for k in ('profile', 'session') if k in event}
        snapshot = {**self._session, **event}
        if event['event'] in ('applied', 'all_off_confirmed') and self._state.known:
            snapshot.update(active_ids=sorted(self._state.active),
                            confirmed_count=len(self._state.active), state_known=True)
        row = event_row(snapshot)
        for key in P1_FIELDS:
            value = snapshot.get(key, '')
            row[key] = int(value) if isinstance(value, bool) else value
        self.log.append('p1', row)

    def close(self):
        self.log.close()
        return self.log.error
