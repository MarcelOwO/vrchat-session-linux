"""Record the last attempted startup operation for a private, bounded headset trial."""
import json
from dataclasses import asdict
import os
import sys
from pathlib import Path


TRIAL_ENV = 'SRANIPAL_LINUX_EYE_TRIAL'
REPORT_NAME = 'eye-trial.jsonl'


class EyeTrialProgress:
    def __init__(self, stream):
        self.stream = stream
        self.operation = None
        self.worker = None
        self.protocol_version = None
        self.ppu_observation = None
        self.last_rejection = None
        self.last_hid_report = None

    def record(self, **values):
        # Flush transitions before USB I/O so a killed service leaves evidence.
        if self.stream is not None:
            try:
                self.stream.write(json.dumps(values, separators=(',', ':')) + '\n')
                self.stream.flush()
            except OSError as error:
                print(f'Eye trial progress unavailable: {error}', file=sys.stderr)
                self.stream = None

    def enter(self, operation):
        if self.operation != operation:
            self.record(last_operation=operation)
            self.operation = operation

    def observe_protocol(self, session):
        version = getattr(session, 'protocol_version', None)
        if version is not None and version != self.protocol_version:
            self.protocol_version = version
            self.record(protocol_version=version)
        state = getattr(session, 'ppu_state', None)
        if state is not None:
            observation = {'ppu_state': asdict(state),
                           'ppu_authorized': getattr(session, 'ppu_authorized', False)}
            if observation != self.ppu_observation:
                self.record(**observation)
                self.ppu_observation = observation
        rejection = getattr(session, 'startup_rejection', None)
        if rejection is not None and rejection != self.last_rejection:
            self.last_rejection = rejection
            self.record(rejection=rejection)

    def observe_hid(self):
        if self.worker is not None:
            snapshot = self.worker.status_snapshot()
            if snapshot != self.last_hid_report:
                self.record(hid=snapshot)
                self.last_hid_report = snapshot


def open_trial_report():
    from .frames import frame_directory
    path = frame_directory() / REPORT_NAME
    return open(path, 'x', opener=lambda name, flags: os.open(name, flags, 0o600))


def read_trial_report(directory):
    summary = {}
    try:
        with (Path(directory) / REPORT_NAME).open('rb') as stream:
            for line in stream:
                # SIGKILL may interrupt the final write. Keep prior records.
                if line.endswith(b'\n'):
                    summary.update(json.loads(line))
    except FileNotFoundError:
        return None
    return summary
