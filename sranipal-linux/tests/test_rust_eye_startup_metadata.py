"""Compare platform eye startup through the service, simulated USB and both SDK getters."""
import ctypes as C
from contextlib import ExitStack
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.eye_capture import ProtocolError
from sranipal_linux.eye_service import EyeService
from sranipal_linux.eye_session import EyeSession, EyeSessionError
from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_link import ServiceLink
from sranipal_linux.tobii_protocol import decode_service_message
from test_eye_service_integration import FakeTransport, envelope, event_wearable, inner
from test_eye_session import tracker_property, uint
from test_rust_eye_shutdown import LIBRARY
from test_stream_catalog import catalog

UNIT = b''.join(struct.pack('>BII', 20, 4 + len(s), len(s)) + s
                for s in (b'serial\0tail', b'm' * 65, b'line', b'1.0'))
PROPERTIES = (tracker_property(7, b'false') + tracker_property(value=b'VR') +
              tracker_property(7, b'true') + tracker_property(8, b'L' * 80) +
              tracker_property(11, b'\xff') + tracker_property(90, b'unknown'))
STATE = tracker_property(1, b'false') + tracker_property(7, b'0xff') + tracker_property(89, b'\xff')
CATALOG = catalog((0x505, b'gaze\0pad', b'x' * 68, 2), (0xffffffff, b'\xff', b'', 0),
                  (0x505, b'gaze', b'', 3))
DEFAULTS = {1000: uint(65544), 1600: uint(0) * 3, 1420: UNIT, 1330: PROPERTIES,
            1490: STATE, 1200: CATALOG, 1220: b'', 1230: b''}


@dataclass(frozen=True)
class Case:
    name: str
    discover: bool = True
    serial: str = 'serial'
    changed_opcode: int = 0
    body: bytes = b''
    status: int = 0
    stops_at: int = 0
    timeout: bool = False


CASES = (
    Case('catalogue enabled'),
    Case('catalogue disabled', discover=False),
    Case('serial mismatch', serial='other', stops_at=1420),
    Case('truncated unit information', changed_opcode=1420, body=UNIT[:-1], stops_at=1420),
    Case('protocol version below property floor', changed_opcode=1000, body=uint(65539), stops_at=1420),
    Case('missing integration type', changed_opcode=1330, body=tracker_property(5, b'true'), stops_at=1330),
    Case('invalid state flag', changed_opcode=1490, body=tracker_property(3, b'yes'), stops_at=1490),
    Case('device rejected properties', changed_opcode=1330, status=7, stops_at=1330),
    Case('truncated stream catalogue', changed_opcode=1200, body=CATALOG[:-1], stops_at=1200),
    Case('late tracker state reply', stops_at=1490, timeout=True),
)


def fields(session):
    return dict(unit=session.unit_info, properties=session.tracker_properties,
                state=asdict(session.tracker_state_result) if session.tracker_state_result else None,
                paused=session.device_paused, power_save=session.power_save_active,
                calibration=session.device_calibration_active, catalogue=session.device_properties.get('stream_types'))


@enrolled_eye_sdk
def run(check, backend, case, native_path):
    with tempfile.TemporaryDirectory(prefix='srl-startup-metadata-') as temporary, ExitStack() as stack:
        directory = Path(temporary)
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(SRANIPAL_LINUX_FRAME_DIR=temporary, SRANIPAL_LINUX_HID_NODE='frame',
                   SRANIPAL_LINUX_RUST_LIBRARY=str(native_path), SRANIPAL_LINUX_WIRE=backend)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        native_opcodes = []
        if backend == 'rust':
            from sranipal_linux.rust_startup_metadata import RustStartupMetadata
            accept = RustStartupMetadata.accept

            def receive(owner, opcode, body):
                native_opcodes.append(opcode)
                return accept(owner, opcode, body)

            stack.enter_context(patch.object(RustStartupMetadata, 'accept', receive))
        transport = FakeTransport()
        now = 10.
        link = ServiceLink(transport, platform_channel=0, clock=lambda: now)
        link.open_platform_channel(20.)
        session = EyeSession(link, response_profile='platform-service', expected_unit_serial=case.serial,
                             streams=(0x505,), discover_stream_types=case.discover, allow_partial_measurements=True)
        service = stack.enter_context(EyeService(session, association='wearable-only', clock_method='ctrl1', sync_interval=5.,
                                                 clock=lambda: now, clock_ns=lambda: int(now * 1e9)))
        service.start()
        order = []

        def respond(opcode):
            nonlocal now
            request = decode_service_message(transport.writes[-1][8:], backend='python')
            order.append(opcode)
            check.assertEqual((request.message_id, request.opcode), (len(order), opcode))
            body = case.body if opcode == case.changed_opcode else DEFAULTS[opcode]
            status = case.status if opcode == case.changed_opcode else 0
            packet = inner(0x52, request.message_id, opcode, body, status)
            if opcode == 1490:
                # A future catalogue reply in this read cannot answer a later request.
                packet = (inner(0x4e, 0, 3110, uint(1)) + inner(0x4e, 0, 1040) +
                          packet + inner(0x52, request.message_id + 1, 1200, b'premature'))
            wire = envelope(packet)
            transport.reads.append(wire[:6])
            writes = len(transport.writes)
            check.assertFalse(service.step(20.))
            check.assertEqual(len(transport.writes), writes)
            if case.timeout and opcode == case.stops_at:
                now += link.broker.timeout
            transport.reads.append(wire[6:])
            return service.step(now + 10.)

        failure = None
        sdk_outputs = {}
        for opcode in (1000, 1600, 1420, 1330, 1490, *((1200,) if case.discover else ()), 1220):
            if opcode == case.stops_at:
                with check.assertRaises((ProtocolError, EyeSessionError)) as raised:
                    respond(opcode)
                failure = type(raised.exception).__name__
                check.assertEqual(service.state.value, 'failed')
                check.assertEqual(session.state.value, 'closed')
                check.assertTrue(transport.closed)
                check.assertFalse((directory / 'eye.frame').exists())
                break
            respond(opcode)
        observed = fields(session)
        if not case.stops_at:
            check.assertEqual(session.state.value, 'streaming')
            check.assertEqual(observed['unit']['model'], 'm' * 63)
            check.assertEqual(observed['properties'], {'field_7': True, 'integration_type': 'VR',
                                                       'lot_id': 'L' * 64, 'calibration_date': 'ÿ'})
            check.assertEqual(list(observed['properties']), ['field_7', 'integration_type', 'lot_id', 'calibration_date'])
            check.assertEqual((observed['paused'], observed['calibration'], observed['power_save']),
                              (True, True, False))
            check.assertEqual(observed['state']['fields'], ((1, 'false'), (7, '0xff'), (89, 'ÿ')))
            if case.discover:
                check.assertEqual([row['wire_id'] for row in observed['catalogue']], [0x505, 0xffffffff, 0x505])
            else:
                check.assertIsNone(observed['catalogue'])
            transport.reads.append(envelope(inner(0x53, 0, 0x505, event_wearable(41))))
            frame, = service.step(20.)
            check.assertEqual(frame.frame_sequence, 41)
            sdk = C.CDLL(str(LIBRARY))
            for kind, getter, result in ((0, sdk.GetEyeData, EyeData()), (2, sdk.GetEyeData_v2, EyeDataV2())):
                check.assertEqual(sdk.Initial(kind, None), 0)
                stack.callback(sdk.Release, kind)
                check.assertEqual(getter(C.byref(result)), 0)
                check.assertEqual(result.frame_sequence, 41)
                sdk_outputs['v1' if kind == 0 else 'v2'] = hashlib.sha256(bytes(result)).hexdigest()
            service.stop()
            respond(1230)
            check.assertEqual(session.state.value, 'closed')
            for getter, result in ((sdk.GetEyeData, EyeData()), (sdk.GetEyeData_v2, EyeDataV2())):
                check.assertEqual(getter(C.byref(result)), 13)
        check.assertEqual(len(transport.writes), len(order))
        if case.changed_opcode == 1000:
            check.assertEqual(observed['unit']['serial'], 'serial')
        if case.serial != 'serial':
            check.assertIsNone(observed['unit'])
        if case.status:
            check.assertEqual(session.startup_rejection['wire_status'], case.status)
        if backend == 'rust':
            # Wire rejections and expired replies are handled before payload decoding.
            expected = [op for op in order if op in (1420, 1330, 1490, 1200)
                        and not (op == case.stops_at and (case.status or case.timeout))]
            check.assertEqual(native_opcodes, expected)
        return dict(requests=order, wire_sha256=hashlib.sha256(b''.join(transport.writes)).hexdigest(),
                    retained=observed, error_type=failure, rejection=session.startup_rejection, sdk_sha256=sdk_outputs)


def compare(check, case):
    library = default_library()
    reference = run(check, 'python', case, library)
    native = run(check, 'rust', case, library)
    check.assertEqual(native, reference)
    retained = native.pop('retained')
    return dict(scenario=case.name, **native, unit_retained=retained['unit'] is not None,
                properties_retained=retained['properties'] is not None,
                state_flags=[retained[name] for name in ('paused', 'calibration', 'power_save')],
                catalogue_rows=len(retained['catalogue']) if retained['catalogue'] is not None else None)


def reconnect(check):
    from test_rust_eye_discovery_service import scenario
    with patch.dict(os.environ, SRANIPAL_LINUX_WIRE='rust'):
        return {name: scenario(check, 'rust', replaced, str(LIBRARY))
                for name, replaced in (('original_returns', False), ('serial_replaced', True))}


@unittest.skipUnless(default_library().is_file() and LIBRARY.is_file(), 'Build the native Rust library and C SDK')
class StartupMetadataTests(unittest.TestCase):
    def test_platform_service_matches_each_request_metadata_and_sdk_result(self):
        for case in CASES:
            with self.subTest(case=case.name):
                compare(self, case)

    def test_serial_is_checked_again_on_reconnect_with_an_active_sdk_registration(self):
        reconnect(self)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(dict(scope='Platform eye service with simulated USB and both C SDK getters.',
                              hardware_tested=False,
                              sdk_sequence_for_successful_trials=41,
                              returned_fields_compared=['unit', 'tracker properties', 'tracker state and observations',
                                                        'stream catalogue with duplicate and unknown IDs'],
                              trials=[compare(unittest.TestCase(), case) for case in CASES],
                              reconnect=reconnect(unittest.TestCase())), indent=2))
    else:
        unittest.main()
