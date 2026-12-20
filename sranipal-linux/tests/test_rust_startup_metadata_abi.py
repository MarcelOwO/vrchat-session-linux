"""Public C boundary and Python handle lifetime for startup metadata."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.eye_session import EyeSessionError
from sranipal_linux.rust_library import default_library
from sranipal_linux.rust_startup_metadata import RustStartupMetadata, _library


class MetadataAbiTests(unittest.TestCase):
    def test_c_header_capacity_aliases_terminal_error_and_close(self):
        source = r"""
#include <assert.h>
#include <stdint.h>
#include <string.h>
#include "sranipal_startup_metadata.h"

int main(void) {
    uint64_t id = 0, other = 999;
    struct srl_startup_metadata_reply reply = {999,999};
    uint8_t data[256] = {0};
    const uint8_t field[] = {20,0,0,0,5,0,0,0,1,'x'};
    for (size_t i = 0; i < 4; i++) memcpy(data + i * sizeof(field), field, sizeof(field));
    const size_t size = 4 * sizeof(field);
    assert(srl_startup_metadata_create(65544, (const uint8_t *)"x", 1, 0, &id) == 0);
    assert(srl_startup_metadata_create(65544, (const uint8_t *)"", 0, 0, &other) == 1);
    assert(srl_startup_metadata_create(65544, NULL, 3, 0, &other) == 1);
    assert(other == 999);
    assert(srl_startup_metadata_accept(id,1420,data,size,(uint8_t *)&reply,
                                       sizeof(reply),&reply) == 1);
    assert(reply.written == 999 && reply.next_opcode == 999);
    /* Sizing a complete result leaves the original request pending. The
       second call uses the same storage for the incoming and outgoing bytes. */
    assert(srl_startup_metadata_accept(id,1420,data,size,NULL,0,&reply) == 2);
    assert(reply.written > 1 && reply.next_opcode == 1420);
    assert(srl_startup_metadata_accept(id,1420,data,size,data,sizeof(data),&reply) == 0);
    assert(reply.next_opcode == 1330 && reply.written < sizeof(data));
    data[reply.written] = 0;
    assert(strstr((const char *)data,"\"serial\":\"x\"") != NULL);
    /* Reporting an undersized error also has no side effect. */
    assert(srl_startup_metadata_accept(id,1330,NULL,0,NULL,0,&reply) == 2);
    assert(reply.written && reply.next_opcode == 1330);
    assert(srl_startup_metadata_accept(id,1330,NULL,0,data,sizeof(data),&reply) == 11);
    assert(reply.next_opcode == 0);
    assert(srl_startup_metadata_close(id) == 0 && srl_startup_metadata_close(id) == 0);
    reply.next_opcode = 999;
    assert(srl_startup_metadata_accept(id,1420,NULL,0,data,sizeof(data),&reply) == 4);
    assert(reply.next_opcode == 999);
    return 0;
}
"""
        include = Path(__file__).resolve().parents[1] / 'rust/include'
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / 'startup_metadata'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', str(include),
                            '-x', 'c', '-', '-x', 'none', str(default_library()), '-o', str(program)],
                           input=source, check=True, text=True, capture_output=True)
            subprocess.run([program], check=True, capture_output=True)

    def test_one_caller_can_consume_a_correlated_reply(self):
        payload = (struct.pack('>BII', 20, 5, 1) + b'x') * 4
        session = RustStartupMetadata(65544, 'x', False)
        try:
            def accept(_):
                try:
                    return session.accept(1420, payload)[0]
                except EyeSessionError as error:
                    self.assertIn('Unexpected metadata opcode', str(error))
                    return None

            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(accept, range(8)))
            self.assertEqual(outcomes.count(1330), 1)
            self.assertEqual(outcomes.count(None), 7)
        finally:
            session.close()
        with self.assertRaisesRegex(RuntimeError, 'is closed'):
            session.accept(1420, payload)

    def test_stale_configured_library_has_a_rebuild_diagnostic(self):
        with patch('sranipal_linux.rust_startup_metadata.load_library', return_value=object()):
            with self.assertRaisesRegex(RuntimeError, 'ABI is missing.*Rebuild sranipal-ffi'):
                _library('fake-old-metadata-library')

    def test_wrapper_retries_result_sizing_before_committing(self):
        payload = (struct.pack('>BII', 20, 5, 1) + b'x') * 4
        session = RustStartupMetadata(65544, 'x', False)
        try:
            with patch('sranipal_linux.rust_startup_metadata._INITIAL_CAPACITY_LIMIT', 1):
                opcode, value = session.accept(1420, payload)
            self.assertEqual((opcode, value['serial']), (1330, 'x'))
        finally:
            session.close()
