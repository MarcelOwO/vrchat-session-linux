"""Pipe protocol tests using an owned Python peer, never an XR runtime."""
import array
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from sranipal_linux.openxr_overlay_transport import (
    MAX_PAYLOAD, OpenXROverlayError, OpenXROverlayTransport, _helper_command,
)


PEER = r'''
import os, signal, struct, sys, time
mode = sys.argv[1]
def read_exact(n):
    output = bytearray()
    while len(output) < n:
        block = os.read(0, min(n-len(output), 65536))
        if not block:raise SystemExit(0)
        output.extend(block)
    return bytes(output)
def reply(status=0, payload=b''):
    frame = struct.pack('<iI',status,len(payload)) + payload
    if mode == 'fragments':
        for byte in frame:
            os.write(1,bytes([byte]))
            time.sleep(.0002)
    else:
        os.write(1,frame)
if mode == 'start-error':
    reply(1,b'Required overlay extension is unavailable')
    time.sleep(30)
elif mode == 'no-hello':
    time.sleep(30)
elif mode == 'wrong-hello':
    reply(payload=b'SRXR0')
elif mode == 'oversized':
    os.write(1,struct.pack('<iI',0,4194305))
elif mode == 'short-header':
    os.write(1,b'\0\0')
    raise SystemExit(0)
elif mode == 'bad-utf8':
    reply(1,b'\xff')
else:
    reply(payload=b'SRXR1')
if mode == 'exit-after-hello':raise SystemExit(0)
if mode == 'write-stall':time.sleep(30)
if mode == 'kill-needed':signal.signal(signal.SIGTERM,signal.SIG_IGN)
while True:
    opcode,handle,size = struct.unpack('<III',read_exact(12))
    payload = read_exact(size)
    if mode == 'read-stall':time.sleep(30)
    if opcode == 9:
        if mode == 'no-close-ack':time.sleep(30)
        reply()
        if mode in ('close-stall','kill-needed'):time.sleep(30)
        raise SystemExit(0)
    if mode == 'bad-success':
        reply(payload=b'x')
    elif mode == 'operation-error' and opcode == 8:
        reply(2,b'No valid view poses are available')
    elif opcode == 1:
        reply(payload=struct.pack('<I',3))
    elif opcode == 8:
        reply(payload=struct.pack('<f',.064))
    elif opcode == 10:
        reply(payload=struct.pack('<IIff', 1, 0, 100., 80.) + bytes(32))
    elif opcode == 7:
        width,height=struct.unpack('<II',payload[:8])
        pixels=payload[8:]
        assert len(pixels)==width*height*4
        assert pixels==bytes(range(256))*(len(pixels)//256)
        reply()
    else:
        reply()
'''


class OverlayTransportTests(unittest.TestCase):
    def transport(self, mode='normal', **kwargs):
        result = OpenXROverlayTransport([sys.executable, '-u', '-c', PEER, mode], **kwargs)
        self.addCleanup(result.close)
        return result

    def test_fragmented_replies_and_large_upload_preserve_messages(self):
        transport = self.transport('fragments')
        self.assertEqual(struct.unpack('<I',transport.request(1)),(3,))
        pixels = bytes(range(256))*4096
        self.assertEqual(transport.request(7,3,struct.pack('<II',512,512)+pixels),b'')
        self.assertAlmostEqual(struct.unpack('<f',transport.request(8))[0],.064)
        pointer = transport.request(10, 3)
        self.assertEqual(len(pointer), 48)
        self.assertEqual(struct.unpack_from('<IIff', pointer), (1, 0, 100., 80.))
        transport.close()
        self.assertEqual(transport.process.returncode,0)
        self.assertTrue(transport.process.stdin.closed)
        self.assertTrue(transport.process.stdout.closed)

    def test_nonzero_status_preserves_valid_channel_for_ipd_fallback(self):
        transport = self.transport('operation-error')
        with self.assertRaisesRegex(OpenXROverlayError,'view poses') as caught:
            transport.request(8)
        self.assertEqual(caught.exception.status,2)
        self.assertIsNone(transport.process.poll())
        self.assertEqual(transport.request(1),struct.pack('<I',3))
        transport.close()
        self.assertEqual(transport.process.returncode,0)

    def test_read_only_liveness_detects_helper_exit_without_sending_commands(self):
        transport = self.transport('exit-after-hello')
        self.assertEqual(transport.process.wait(timeout=1.),0)
        with self.assertRaisesRegex(OpenXROverlayError,'exited with status 0'):
            transport.check_alive()
        with self.assertRaises(OpenXROverlayError):transport.close()
        with self.assertRaisesRegex(OpenXROverlayError,'closed'):
            transport.check_alive()

    def test_bad_success_length_closes_channel_before_a_late_reply_can_be_used(self):
        transport = self.transport('bad-success',timeout=.2)
        with self.assertRaisesRegex(OpenXROverlayError,'reply length') as caught:
            transport.request(1)
        self.assertIsNone(caught.exception.status)
        self.assertIsNotNone(transport.process.poll())
        with self.assertRaisesRegex(OpenXROverlayError,'closed'):
            transport.request(8)

    def test_invalid_startup_replies_and_timeout_reap_owned_process(self):
        constructor = subprocess.Popen
        for mode, message in (('start-error','extension'), ('wrong-hello','handshake'),
                              ('oversized','size limit'), ('short-header','completing'),
                              ('bad-utf8','encoding'), ('no-hello','timed out')):
            processes = []
            def spawn(*args,**kwargs):
                process = constructor(*args,**kwargs)
                processes.append(process)
                return process
            with self.subTest(mode=mode), patch('subprocess.Popen',side_effect=spawn):
                before = time.monotonic()
                with self.assertRaisesRegex(OpenXROverlayError,message):
                    self.transport(mode,timeout=.15)
                self.assertLess(time.monotonic()-before,2.)
                self.assertEqual(len(processes),1)
                self.assertIsNotNone(processes[0].poll())
                self.assertTrue(processes[0].stdin.closed)
                self.assertTrue(processes[0].stdout.closed)

    def test_stalled_reads_and_large_writes_are_bounded_and_not_retried(self):
        for mode in ('read-stall','write-stall'):
            with self.subTest(mode=mode):
                transport = self.transport(mode,timeout=.15)
                before = time.monotonic()
                payload = struct.pack('<II',512,512)+bytes(range(256))*4096
                with self.assertRaisesRegex(OpenXROverlayError,'timed out'):
                    transport.request(7,1,payload)
                self.assertLess(time.monotonic()-before,2.)
                self.assertIsNotNone(transport.process.poll())
                with self.assertRaisesRegex(OpenXROverlayError,'closed'):
                    transport.request(1)

    def test_shutdown_terminates_only_its_owned_child_even_when_close_stalls(self):
        for mode in ('close-stall','kill-needed','no-close-ack'):
            with self.subTest(mode=mode):
                transport = self.transport(mode,timeout=.15)
                before = time.monotonic()
                if mode == 'no-close-ack':
                    with self.assertRaisesRegex(OpenXROverlayError,'timed out'):
                        transport.close()
                else:
                    transport.close()
                self.assertLess(time.monotonic()-before,2.)
                self.assertIsNotNone(transport.process.poll())
                transport.close()

    def test_concurrent_requests_are_serialized_and_keep_their_own_reply(self):
        transport = self.transport('fragments')
        def request(index):
            return transport.request(1 if index%2 else 8)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(request,range(24)))
        self.assertEqual(results,[struct.pack('<I',3) if i%2 else struct.pack('<f',.064)
                                  for i in range(24)])

    def test_invalid_arguments_do_not_change_ready_channel(self):
        transport = self.transport()
        for opcode,handle,payload in ((True,0,b''),(0,0,b''),(11,0,b''),
                                     (1,-1,b''),(1,2**32,b''),(1,True,b''),
                                     (1,0,bytes(MAX_PAYLOAD+1))):
            with self.subTest(opcode=opcode,handle=handle), self.assertRaises(ValueError):
                transport.request(opcode,handle,payload)
        with self.assertRaises(TypeError):transport.request(1,payload='text')
        wide = memoryview(array.array('I',[0])*(MAX_PAYLOAD//4+1))
        with self.assertRaises(ValueError):transport.request(1,payload=wide)
        self.assertEqual(transport.request(1),struct.pack('<I',3))

    def test_public_close_request_and_context_cleanup_are_idempotent(self):
        transport = self.transport()
        with transport:
            self.assertEqual(transport.request(9),b'')
        self.assertEqual(transport.process.returncode,0)
        with self.assertRaisesRegex(OpenXROverlayError,'closed'):
            transport.request(8)
        transport.close()

    def test_start_failure_and_configuration_validation(self):
        with self.assertRaisesRegex(OpenXROverlayError,'Could not start'):
            OpenXROverlayTransport(['/no/such/sranipal-overlay-helper'])
        for timeout in (True,0,-1,float('nan'),float('inf'),'1'):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                OpenXROverlayTransport([sys.executable],timeout=timeout)
        for command in ('executable --argument',Path('/example'),[],[''],['bad\0name']):
            with self.subTest(command=command), self.assertRaises(ValueError):
                _helper_command(command)
        with patch.dict(os.environ,SRANIPAL_LINUX_OPENXR_HELPER='/path with spaces/helper'):
            self.assertEqual(_helper_command(None),['/path with spaces/helper'])
        with patch.dict(os.environ,SRANIPAL_LINUX_OPENXR_HELPER=''):
            with self.assertRaises(ValueError):_helper_command(None)
        with patch.dict(os.environ,{},clear=True), patch('shutil.which',return_value='/installed/helper'):
            self.assertEqual(_helper_command(None),['/installed/helper'])


if __name__ == '__main__':
    unittest.main()
