"""Replay retained original SDK lifecycle traces against a simulated IPC peer.

The peer deliberately uses the oracle's synthetic transitions, not the runtime
registry. These tests isolate SDK ordering, output handles and return values
from physical acquisition and from the separate service-lifecycle tests.
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch

from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests


class OraclePeer:
    names = {10: 'ViveSR_CreateModule', 11: 'ViveSR_InitialModule',
             12: 'ViveSR_StartModule', 13: 'ViveSR_StopModule',
             14: 'ViveSR_ReleaseModule', 15: 'ViveSR_DestroyModule',
             16: 'ViveSR_LinkModule', 19: 'ViveSR_GetParameterBool',
             21: 'ViveSR_GetModuleInfo'}

    def __init__(self):
        self.kinds, self.states = {}, {}
        self.next_id = 100
        self.calls, self.occurrences, self.faults = [], {}, {}
        self.create_error_output = 0
        self.available, self.parameter_return = True, 0

    def begin(self):
        self.calls.clear()
        self.occurrences.clear()

    def handle(self, packet):
        header = RuntimeRequestHeader.decode(packet[:14])
        name = self.names[header.command]
        argument, = struct.unpack_from('<h', packet, 8)
        self.calls.append((name, argument))
        occurrence = self.occurrences.get(name, 0)+1
        self.occurrences[name] = occurrence
        status = self.faults.pop((name, occurrence), 0)
        payload = b''
        if header.command == 10:
            if status:
                module = self.create_error_output
            else:
                if argument not in self.kinds:
                    self.kinds[argument] = self.next_id
                    self.states[self.next_id] = 0
                    self.next_id += 1
                module = self.kinds[argument]
            payload = struct.pack('<i', module)
        elif not status:
            if header.command in (11,14):
                self.states[argument] = 1
            elif header.command == 12:
                self.states[argument] = 2
            elif header.command == 13:
                self.states[argument] = 3
            elif header.command == 15:
                self.states.pop(argument, None)
                self.kinds = {kind: value for kind, value in self.kinds.items() if value != argument}
            elif header.command == 19:
                status, payload = self.parameter_return, bytes([self.available])
            elif header.command == 21:
                record = bytearray(20)
                struct.pack_into('<h', record, 4, self.states.get(argument, 0))
                payload = bytes(record)
                status = 0 if argument in self.states else 1011
        return struct.pack('<Hi', header.sequence, status)+payload


@unittest.skipUnless(os.getenv('SRANIPAL_TEST_LIBRARY'), 'Native library required')
class NativeSDKLifecycleTests(unittest.TestCase):
    def test_native_calls_match_retained_original_lifecycle_traces(self):
        directory = Path(__file__).resolve().parents[1]/'tests/fixtures'
        evidence = json.loads((directory/'sdk-status-lifetime-conformance.json').read_text())
        fixture = (directory/evidence['trace_fixture']['file']).read_bytes()
        self.assertEqual(hashlib.sha256(fixture).hexdigest(), evidence['trace_fixture']['sha256'])
        recorded = json.loads(fixture)
        cases = recorded['extended_lifecycle_scenarios']
        self.assertEqual(len(cases), evidence['extended_scenario_count'])
        successful = evidence['successful_lifecycle_scenarios']
        failures = evidence['partial_initialization_failure_scenarios']
        base = recorded['base_lifecycle_traces']
        self.assertEqual(len(base),len(successful)+len(failures))
        failed = iter(failures)
        for trace in base:
            if trace[1]['result'] == 0:
                cases.append({'case':'base-mixed-version-lifetime',
                              'selector':trace[0]['selector'],'trace':trace})
            else:
                failure = next(failed)
                self.assertEqual(failure['initial_order'],[trace[0]['selector'],trace[1]['selector']])
                cases.append({'case':'initial-failure-rollback','selector':trace[1]['selector'],
                              'failed_import':failure['failed_import'],'failed_occurrence':1,
                              'fault_trace_index':1,'trace':trace})
        self.assertEqual(len(cases),evidence['scenario_count'])
        lib = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')))
        port, _ = host.start(0, 0)
        original = ContextRequests.handle
        peer = None

        def handle(context, packet):
            if RuntimeRequestHeader.decode(packet[:14]).command in OraclePeer.names:
                return peer.handle(packet)
            return original(context, packet)

        try:
            with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,
                    {**{key: value for key, value in os.environ.items() if not key.startswith('SRANIPAL_LINUX_')},
                     'SRANIPAL_LINUX_MASTER_PORT': str(port), 'SRANIPAL_LINUX_FRAME_DIR': directory,
                     'SRANIPAL_LINUX_HID_NODE': 'frame', 'SRANIPAL_LINUX_EYE_ENABLED': '1'}, clear=True), patch.object(
                    ContextRequests, 'handle', handle):
                for case in cases:
                    with self.subTest(case=case['case'], selector=case['selector'],
                                      prior=case.get('prior_selector'), failed_import=case.get('failed_import'),
                                      occurrence=case.get('failed_occurrence'), reply_handle=case.get('reply_handle')):
                        lib.SRanipalLinux_DestroyRuntimeConnection()
                        peer = OraclePeer()
                        os.environ['SRANIPAL_LINUX_HID_NODE'] = (
                            'invalid-node' if case['case'] == 'non-pro-eye-camera-only' else 'frame')
                        for index, row in enumerate(case['trace']):
                            peer.begin()
                            if index == case.get('fault_trace_index', len(case['trace'])-1):
                                name = case['case']
                                if name == 'release-ignores-confirmed-stop-error':
                                    peer.faults = {('ViveSR_StopModule', case['failed_stop']): 1026}
                                elif name in ('initial-failure-rollback', 'create-error-output-controls-rollback-handle'):
                                    failure = case.get('failed_import', 'ViveSR_CreateModule')
                                    occurrence = case['failed_occurrence']
                                    peer.faults = {(failure, occurrence): 1026}
                                    if failure == 'ViveSR_CreateModule':
                                        fields = case['trace'][index-1]['stored_handles'] if index else {}
                                        field = (('face_camera' if case['selector'] & 1 else 'eye_camera')
                                                 if occurrence == 1 else
                                                 ('legacy_eye', 'legacy_lip', 'modern_eye', 'modern_lip')[case['selector']])
                                        peer.create_error_output = case.get('reply_handle', fields.get(field, 0))
                                elif name == 'rollback-error-short-circuits-only-one-handle':
                                    peer.faults = {('ViveSR_LinkModule', 1): 1026,
                                                   (case['cleanup_error_import'], case['cleanup_error_occurrence']): 1036}
                                elif name == 'accept-invalid-change-only-at-initial':
                                    peer.faults = {('ViveSR_InitialModule', case['initial_occurrence']): 1021}
                                elif name == 'eye-availability-uses-byte-not-return-code':
                                    peer.available, peer.parameter_return = case['available'], case['query_error']
                                elif name == 'failed-initial-readiness-is-observable':
                                    peer.faults = {(case['failed_import'], 1): 1026}
                            output = ctypes.c_int32(99)
                            function = getattr(lib, row['method'])
                            result = (function(row['selector'], ctypes.byref(output)) if row['method'] == 'GetStatus'
                                      else function(row['selector'], None) if row['method'] == 'Initial'
                                      else function(row['selector']))
                            self.assertEqual(result, row['result'])
                            if row['method'] == 'GetStatus':
                                self.assertEqual(output.value, row['output'])
                            expected = [tuple(call) for call in row['calls'] if call[0] != 'ViveSR_GetContextInfo']
                            self.assertEqual(peer.calls, expected)
                            self.assertFalse(peer.faults, 'The configured peer error was not exercised')
        finally:
            lib.SRanipalLinux_DestroyRuntimeConnection()
            host.close()


if __name__ == '__main__':
    unittest.main()
