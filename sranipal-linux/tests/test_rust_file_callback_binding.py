"""Check the native file callback boundary with caller-owned local sockets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import socket
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.rust_file_callback import RustFileCallbacks
from sranipal_linux.rust_library import default_library


@unittest.skipUnless(default_library().is_file(), 'Build the Rust callback library first')
class FileCallbackBindingTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        root = resources.enter_context(tempfile.TemporaryDirectory())
        resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=root))
        self.callbacks = RustFileCallbacks()

    def test_state_failure_returns_original_exception_and_leaves_socket_owned_by_caller(self):
        error = RuntimeError('tracking state expired')

        def failed():
            raise error

        with ThreadPoolExecutor(max_workers=1) as pool:
            peer, server = socket.socketpair()
            with peer, server:
                worker = pool.submit(self.callbacks.serve_peer, server, 14, (), failed)
                peer.sendall(bytes.fromhex('0053500000210000'))
                self.assertIs(worker.exception(timeout=2), error)
                server.sendall(b'end')
                server.shutdown(socket.SHUT_WR)
                with peer.makefile('rb') as reader:
                    self.assertTrue(reader.read().endswith(b'end'))

    def test_invalid_state_cannot_wrap_generation_or_be_treated_as_ready(self):
        for result in [(True, True, -1), (True, True, 1 << 64), (True, 1, 0)]:
            with self.subTest(result=result):
                peer, server = socket.socketpair()
                with peer, server:
                    peer.sendall(bytes.fromhex('0053500000210000'))
                    with self.assertRaises(ValueError):
                        self.callbacks.serve_peer(server, 11, [], lambda: result)

    def test_invalid_sources_and_fd_fail_before_handshake(self):
        peer, server = socket.socketpair()
        with peer, server:
            for kind, sources in [(9, ()), (9, ('lip', 'lip')), (9, ('eye',)), (11, (None,)), (13, ())]:
                with self.subTest(kind=kind, sources=sources), self.assertRaises(ValueError):
                    self.callbacks.serve_peer(server, kind, sources, lambda: (False, False, 0))
        with self.assertRaises(ValueError):
            self.callbacks.serve_peer(server, 15, ('lip',), lambda: (False, False, 0))
