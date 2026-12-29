"""Common P1 event file for the operator and the single-droplet experiment."""
from datetime import datetime
from pathlib import Path
import secrets

from dmf.recording import AsyncCsvLog, ElectrodeEventStream, EVENT_FIELDS, event_row

P1_FIELDS = ('profile', 'session', 'pg5', 'pg12', 'ovp_ok', 'faults', 'scan_ok',
             'released', 'confirmed_count')
POWER_FIELDS = ('operation', 'requested_bus_v', 'requested_hz', 'result', 'revision',
                'state', 'fault', 'bus', 'ito_target_v', 'hz', 'main_mv', 'ito_mv',
                'main_dac', 'ito_dac', 'ref_mv', 'valid', 'ready', 'bridge', 'pins', 'age', 'clear')


class P1Journal:
    @classmethod
    def operator(cls, directory=None, *, paired=False):
        prefix = 'Backplane' if paired else 'P1'
        root = Path(directory) if directory else Path.home() / 'DMF' / prefix
        root.mkdir(exist_ok=True, parents=True)
        name = prefix + datetime.now().strftime("_%Y%m%d_%H%M%S_") + secrets.token_hex(4)
        return cls(root / (name + ".csv"), paired=paired)

    def __init__(self, path, *, paired=False):
        self.path = Path(path)
        self.fields = P1_FIELDS + (POWER_FIELDS if paired else ())
        self._session = {}
        self._state = ElectrodeEventStream()
        self._state.subscribe(self._record)
        self.log = AsyncCsvLog({'p1': (self.path, EVENT_FIELDS + self.fields)})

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
        for key in self.fields:
            value = snapshot.get(key, '')
            row[key] = int(value) if isinstance(value, bool) else value
        self.log.append('p1', row)

    def close(self):
        self.log.close()
        return self.log.error
