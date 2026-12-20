"""Exercise two independent compiled SDK clients against one private Rust-backed host."""
from contextlib import ExitStack
import ctypes as C
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

from sranipal_linux.frames import EyeDataV2
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.rust_eye_predictor import RustEyePredictor
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_link import UsbServiceMessage
from test_rust_hosted_eye_prediction import ASSETS, SDK, STEREO_LEVELS, private_runtime, records, source


def open_sdk():
    library = C.CDLL(str(SDK))
    library.Initial.argtypes = [C.c_int32, C.c_void_p]
    return library


def get_eye(library):
    frame = EyeDataV2()
    status = library.GetEyeData_v2(C.byref(frame))
    if status:
        raise RuntimeError(f'GetEyeData_v2 returned {status}')
    return frame.frame_sequence


def sdk_peer():
    library = open_sdk()
    print(json.dumps(library.Initial(2, None)), flush=True)
    if sys.stdin.readline() == 'release\n':
        print(json.dumps([get_eye(library), library.Release(2)]), flush=True)


def joint_sdk_peer():
    library = open_sdk()
    library.Release.argtypes = [C.c_int32]
    selectors = (2, 3)
    initialized = [library.Initial(selector, None) for selector in selectors]
    print(json.dumps(initialized), flush=True)
    if any(initialized) or sys.stdin.readline() != 'release\n':
        raise RuntimeError('Joint SDK peer failed to initialize or receive its release request')
    released = [library.Release(selector) for selector in selectors]
    print(json.dumps(released), flush=True)
    if any(released):
        raise RuntimeError('Joint SDK peer failed to release both channels')


def stop_peer(child):
    if child.poll() is None:
        child.kill()
    child.communicate(timeout=5)


def run():
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
        root = Path(directory)
        cleanup.enter_context(private_runtime(root))
        predictor = cleanup.enter_context(RustEyePredictor(ASSETS))
        service = source(predictor, lambda: 1 + service.runtime.frames_published * .012)
        cleanup.callback(service.runtime.close)
        messages = iter(records(STEREO_LEVELS))

        def publish_next():
            for message, offset in messages:
                service.runtime.session.offset = offset
                service.runtime.consume(UsbServiceMessage(0, message))
                if message.opcode == 0x505:
                    return read_live_frame('eye', directory=root).data.frame_sequence
            raise AssertionError('Replay ended early')

        host = RuntimeHost(service, registry_backend='rust')
        port, _ = host.start(0, 0)
        cleanup.callback(host.close)
        os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(port)
        sdk = open_sdk()
        sdk.SRanipalLinux_DestroyRuntimeConnection()
        cleanup.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
        check.assertEqual(sdk.Initial(2, None), 0)
        child = subprocess.Popen([sys.executable, __file__, '--sdk-peer'],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        cleanup.callback(stop_peer, child)
        if not select.select([child.stdout], [], [], 10)[0]:
            raise TimeoutError('Second SDK process did not initialize')
        check.assertEqual(json.loads(child.stdout.readline()), 0)
        registry = host._module_registry
        handles = [registry.modules[kind] for kind in (11, 14)]
        check.assertNotEqual(*handles)
        for handle in handles:
            check.assertEqual(registry.owners[handle], {os.getpid(), child.pid})
        before = publish_next()
        check.assertEqual(get_eye(sdk), before)
        output, _ = child.communicate('release\n', timeout=5)
        check.assertEqual(child.returncode, 0)
        check.assertEqual(json.loads(output), [before, 0])
        for handle in handles:
            check.assertEqual(registry.states[handle], 2)
            check.assertEqual(registry.owners[handle], {os.getpid()})
        after = publish_next()
        check.assertGreater(after, before)
        check.assertEqual(get_eye(sdk), after)
        check.assertEqual(sdk.Release(2), 0)
        for handle in handles:
            check.assertEqual(registry.states[handle], 3)
            check.assertFalse(registry.owners[handle])
        return dict(registry_backend=host.registry_backend, sdk_processes=2, module_kinds=[11, 14],
                    owners_per_module=[2, 1, 0], module_states_after_each_release=[2, 3],
                    common_sdk_sequence=before, surviving_sdk_sequence=after)


@unittest.skipUnless(SDK.is_file() and default_library().is_file(), 'Requires compiled Linux SDK and Rust library')
class RegistryClientTests(unittest.TestCase):
    def test_other_process_keeps_reading_after_sdk_release(self):
        run()


if __name__ == '__main__':
    if sys.argv[1:] == ['--sdk-peer']:
        sdk_peer()
    elif sys.argv[1:] == ['--joint-sdk-peer']:
        joint_sdk_peer()
    elif sys.argv[1:] == ['--report']:
        print(json.dumps(run(), indent=2))
    else:
        unittest.main()
