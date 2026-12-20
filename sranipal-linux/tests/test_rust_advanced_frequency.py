"""Offline advanced gaze-rate control on the platform service and the public Rust C ABI."""
from contextlib import ExitStack
import errno
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux import rust_control, rust_frequency
from sranipal_linux.advanced_frequency import load_frequency, save_frequency
from sranipal_linux.device_properties import inspect_advanced_frequencies
from sranipal_linux.eye_device_control import request_control
from sranipal_linux.local_calibration_profile import tracker_state_path
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_protocol import ServiceMessage, ServiceProtocolError, decode_service_message
from test_advanced_frequency import pairs
from test_eye_service_integration import envelope, inner
from test_native_launch_calibration import SimulatedCalibrationTracker


def last_request(tracker):
    return decode_service_message(tracker.transport.writes[-1][8:], backend='python')


@unittest.skipUnless(default_library().is_file(), 'Build sranipal-ffi')
class AdvancedFrequencyParityTests(unittest.TestCase):
    def test_live_control_socket_with_simulated_usb_matches_backends(self):
        for outcome in ('acknowledged', 'storage_error', 'rejected', 'malformed_ack', 'timeout'):
            with self.subTest(outcome=outcome):
                self.assertEqual(self._control('python', outcome), self._control('rust', outcome))

    def _control(self, backend, outcome):
        other = 'python' if backend == 'rust' else 'rust'
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            directory = Path(folder)
            stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=folder, XDG_RUNTIME_DIR=folder,
                                           SRANIPAL_LINUX_FRAME_DIR=folder, SRANIPAL_LINUX_WIRE=backend,
                                           SRANIPAL_LINUX_HID_NODE='frame'))
            tracker = SimulatedCalibrationTracker(self, persist_advanced_frequency=True)
            stack.enter_context(tracker.service)
            self.assertEqual(tracker.session.payload_backend, backend)
            # Reconfiguring the process after construction must leave this session's backend pinned.
            stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_WIRE=other))
            native_load = stack.enter_context(patch.object(rust_frequency, 'load', wraps=rust_frequency.load))
            native_save = stack.enter_context(patch.object(rust_frequency, 'save', wraps=rust_frequency.save))
            transform = stack.enter_context(patch.object(rust_control, 'transform', wraps=rust_control.transform))
            tracker.start()
            self.assertEqual(tracker.session.startup_frequency_outcome, 'no_saved_rate')
            self.assertEqual(native_load.call_count, int(backend == 'rust'))
            save_frequency('serial', 60, backend=other)
            native_save.reset_mock()
            tracker.service.enable_device_control_api(directory=directory)

            def submit(action, **fields):
                queued = request_control(dict(action=action, property='advanced_output_frequency', **fields),
                                         directory=directory)
                self.assertEqual(queued['outcome'], 'queued')
                tracker.step()
                return queued['request_id']

            def result(token):
                return request_control(dict(action='result', request_id=token), directory=directory)

            token = submit('set', value=120)
            previous_id = last_request(tracker).message_id
            tracker.respond(1670, pairs((4, 90), (9, 120), (3, 120)))
            setter = last_request(tracker)
            self.assertEqual((setter.opcode, setter.payload), (1660, pairs((9, 120))[18:]))
            tracker.transport.reads.append(envelope(inner(0x52, previous_id, 1660)))
            tracker.step()
            self.assertEqual(result(token)['outcome'], 'pending')
            self.assertEqual(load_frequency('serial', backend=other), 60)
            self.assertEqual(native_save.call_count, 0)
            self.assertEqual(sum(c.args[:2] == (7, 1670) for c in transform.call_args_list),
                             int(backend == 'rust'))

            if outcome == 'timeout':
                tracker.now += tracker.link.broker.timeout + 0.01
                tracker.step()
                # The late ACK cannot make an uncertain setter successful or change its disk setting.
                tracker.transport.reads.append(envelope(inner(0x52, setter.message_id, 1660)))
                tracker.step()
            elif outcome == 'malformed_ack':
                tracker.respond(1660, b'x')
            elif outcome == 'storage_error':
                settings_dir = tracker_state_path('serial', 'frequency', '.bin').parent
                retained = settings_dir.rename(directory / 'retained')
                settings_dir.write_bytes(b'blocked')
                try:
                    tracker.respond(1660)
                finally:
                    settings_dir.unlink()
                    retained.rename(settings_dir)
            else:
                tracker.respond(1660, status=0 if outcome == 'acknowledged' else 0x20000508)
            tracker.step()
            record = result(token)
            uncertain = outcome in ('timeout', 'malformed_ack')
            accepted = outcome in ('acknowledged', 'storage_error')
            expected = 'acknowledged' if accepted else 'uncertain' if uncertain else 'rejected'
            self.assertEqual(record['outcome'], expected)
            written = outcome == 'acknowledged'
            self.assertEqual(record.get('saved'), written if accepted else None)
            self.assertEqual('save_error' in record, outcome == 'storage_error')
            self.assertEqual(native_save.call_count, int(accepted and backend == 'rust'))
            self.assertEqual(tracker.session.frequency_write_unconfirmed, uncertain)
            self.assertEqual(load_frequency('serial', backend=other), 120 if written else 60)
            if accepted:
                query = submit('query')
                tracker.respond(1650, setter.payload)
                tracker.step()
                reply = result(query)
                self.assertEqual((reply['outcome'], reply['value']), ('complete', [9, 120]))
            tracker.stop()
            opcodes = [decode_service_message(w[8:], backend='python').opcode for w in tracker.transport.writes]
            self.assertEqual(opcodes.count(1660), 1)
            return tracker.transport.writes

    def test_either_writer_can_publish_existing_settings_for_both_readers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_STATE_HOME=tmp):
            serial = '相機/left-é'
            name = hashlib.sha256(serial.encode()).hexdigest() + '.bin'
            path = Path(tmp, 'sranipal-linux', 'frequency', name)
            self.assertEqual(tracker_state_path(serial, 'frequency', '.bin'), path)
            for writer in ('python', 'rust'):
                for hz in (0, 120, 0x78563412, 0xffffffff):
                    save_frequency(serial, hz, backend=writer)
                    self.assertEqual(path.read_bytes(), hz.to_bytes(4, 'little'))
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    for reader in ('python', 'rust'):
                        self.assertEqual(load_frequency(serial, backend=reader), hz)
                        self.assertIsNone(load_frequency('another', backend=reader))
                for invalid in (True, -1, 1.5, 0x100000000):
                    with self.assertRaises(ValueError):
                        save_frequency(serial, invalid, backend=writer)
                self.assertEqual(path.read_bytes(), b'\xff' * 4)

    def test_bad_setting_length_fifo_and_directory_errors(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_STATE_HOME=tmp):
            path = tracker_state_path('serial', 'frequency', '.bin')
            path.parent.mkdir(parents=True)
            for length in (0, 1, 3, 5):
                path.write_bytes(b'x' * length)
                for backend in ('python', 'rust'):
                    with self.assertRaisesRegex(ValueError, '^Invalid saved advanced output frequency$'):
                        load_frequency('serial', backend=backend)
            path.unlink()
            os.mkfifo(path)
            for backend in ('python', 'rust'):
                with self.assertRaisesRegex(ValueError, '^Saved frequency must be a regular file$'):
                    load_frequency('serial', backend=backend)
            path.unlink()
            path.mkdir()
            for backend in ('python', 'rust'):
                with self.assertRaises(IsADirectoryError) as caught:
                    load_frequency('serial', backend=backend)
                self.assertEqual(caught.exception.errno, errno.EISDIR)

    def test_selection_validates_all_4094_pairs_before_using_the_first_mode(self):
        body = pairs((7, 120), *((3, 90),) * 4092, (9, 120))
        for backend in ('python', 'rust'):
            def inspect(data):
                return inspect_advanced_frequencies(ServiceMessage(0x52, 1, 0, 1670, 0, data),
                                                    120, backend=backend)
            self.assertEqual(inspect(body), (4094, 7))
            self.assertEqual(inspect(pairs((0, 120), (2, 120))), (2, None))
            for damaged in (body[:-1], body + b'x', body[:-9] + b'\0' + body[-8:]):
                with self.assertRaises(ServiceProtocolError):
                    inspect(damaged)

    def test_c_client_failure_preserves_outputs_and_linux_path_bytes(self):
        source = r"""
#include "sranipal_control.h"
#include <assert.h>
#include <errno.h>
#include <string.h>
int main(int argc, char **argv) {
    assert(argc == 5);
    uint32_t hz = 1001;
    assert(srl_frequency_load(NULL, &hz) == 4 && hz == 1001);
    assert(srl_frequency_load(argv[1], NULL) == 4);
    assert(srl_frequency_save(NULL, 90) == 4);
    assert(srl_frequency_load(argv[1], &hz) == 1 && hz == 1001);
    assert(srl_frequency_load(argv[2], &hz) == 2 && hz == 1001);
    assert(srl_frequency_load(argv[3], &hz) == 3 && hz == 1001);
    assert(srl_frequency_load(argv[4], &hz) == -EISDIR && hz == 1001);
    assert(srl_frequency_save(argv[1], 0xfedcba98) == 0);
    assert(srl_frequency_load(argv[1], &hz) == 0 && hz == 0xfedcba98);
    const uint8_t empty[] = {5,0,0,0,4,0,1,1,0,2,0,0,0,4,0,0,0,0};
    size_t written = 1001;
    uint8_t out[8], sentinel[8];
    memset(out, 0xa5, sizeof out);
    memcpy(sentinel, out, sizeof out);
    assert(srl_control_transform(7,1670,120,empty,sizeof empty,out,7,&written) == 1);
    assert(written == 1001 && !memcmp(out, sentinel, 8));
    assert(srl_control_transform(7,1670,120,empty,1,out,8,&written) != 0);
    assert(written == 1001 && !memcmp(out, sentinel, 8));
    assert(srl_control_transform(7,1670,120,empty,sizeof empty,out,8,&written) == 0);
    assert(written == 8 && !memcmp(out, (uint8_t[8]){0}, 8));
    return 0;
}
"""
        include = Path(__file__).resolve().parents[1] / 'rust/include'
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp, 'consumer')
            bad = Path(tmp, 'short')
            bad.write_bytes(b'x')
            fifo = Path(tmp, 'fifo')
            os.mkfifo(fifo)
            path = os.fsencode(tmp) + b'/rate-\xff'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', include, '-x', 'c',
                            '-', '-x', 'none', default_library(), '-o', binary], input=source, text=True,
                           check=True)
            subprocess.run([binary, path, bad, fifo, tmp], timeout=5, check=True)
            self.assertEqual(rust_frequency.load(path), 0xfedcba98)
