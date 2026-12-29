"""Clock-aligned digital status and matrix receipts for the P1 operator."""
from datetime import datetime
from pathlib import Path
import secrets

from dmf.recording import AsyncCsvLog, EVENT_FIELDS, event_row

P1_FIELDS = ('profile', 'session', 'pg5', 'pg12', 'ovp_ok', 'faults', 'scan_ok', 'released')


class P1Journal:
    def __init__(self, directory=None):
        root = Path(directory) if directory else Path.home() / 'DMF' / 'P1'
        root.mkdir(exist_ok=True, parents=True)
        name = datetime.now().strftime("P1_%Y%m%d_%H%M%S_") + secrets.token_hex(4)
        self.path = root / (name + ".csv")
        self.log = AsyncCsvLog({'p1': (self.path, EVENT_FIELDS + P1_FIELDS)})

    def append(self, event):
        row = event_row(event)
        for key in P1_FIELDS:
            value = event.get(key, '')
            row[key] = int(value) if isinstance(value, bool) else value
        self.log.append('p1', row)

    def close(self):
        self.log.close()
        return self.log.error
